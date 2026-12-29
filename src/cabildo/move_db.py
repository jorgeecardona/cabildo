"""The databases of an export: copy a live one, cut it to one folder, fit it to a new machine.

``chat.db`` is in use while it is copied, so every copy goes through SQLite's backup API. An
import into a machine that already has a bus database adds the rows it does not have and changes
none. A row's local ``id`` means nothing on another machine, so those tables are matched on the
columns in ``_LOCAL_ID``.
"""

from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from . import store
from .move_paths import Remap, under

# Columns that hold a path on the machine that wrote the row.
_PATH_COLUMNS = ("cwd", "project", "path", "folder", "worktree", "log", "scope")

# Tables with their own key: a row with the same key is the same row.
_SAME_KEY = (
    "sessions",
    "topics",
    "subscriptions",
    "transcript_messages",
    "friction",
    "session_minutes",
    "grants",
    "spawns",
    "ci_cursors",
    "ci_events",
    "workspaces",
    "plan_samples",
    "usage_messages",
    "presence",
    "reminded",
    "billed_days",
)

# Tables numbered on each machine: the columns that say two rows are the same one.
_LOCAL_ID: dict[str, tuple[str, ...]] = {
    "intents": ("created_at", "from_session", "action"),
    "decisions": ("created_at", "title"),
    "session_notes": ("created_at", "session_id", "text"),
    "session_tags": ("at", "meta_key", "tag", "op"),
    "crons": ("created_at", "session_id", "prompt"),
    "restarts": ("at", "old_session"),
    "tool_requests": ("guid",),
    "feed_events": ("project", "feed", "key", "first_at"),
    "schedule": ("created_at", "host", "line_at"),
    "proposals": ("created_at", "title"),
    "goals": ("project", "role", "set_at"),
    "gateway_usage": ("ts", "upstream", "model", "input", "output"),
}

# What one folder keeps: the condition a row must meet. Every other table is emptied.
_BY_SESSION = "session_id IN (SELECT id FROM keep)"
_FOLDER_ROWS: dict[str, str] = {
    "sessions": _BY_SESSION,
    "subscriptions": _BY_SESSION,
    "transcript_messages": _BY_SESSION,
    "friction": _BY_SESSION,
    "crons": _BY_SESSION,
    "session_notes": _BY_SESSION,
    "usage_messages": _BY_SESSION,
    "session_minutes": _BY_SESSION,
    "decisions": _BY_SESSION,
    "session_tags": "meta_key IN (SELECT id FROM keep)",
    "intents": "from_session IN (SELECT id FROM keep)",
    "messages": "from_session IN (SELECT id FROM keep) OR to_session IN (SELECT id FROM keep)",
    "reads": f"{_BY_SESSION} AND message_id IN (SELECT id FROM messages)",
    "deliveries": f"{_BY_SESSION} AND message_id IN (SELECT id FROM messages)",
}


@contextmanager
def _open(path: Path) -> Generator[sqlite3.Connection]:
    conn = sqlite3.connect(str(path), timeout=30.0)
    try:
        yield conn
    finally:
        conn.close()


def _tables(conn: sqlite3.Connection) -> list[str]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    ]


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]


def upgrade(path: Path) -> None:
    """Bring a bus database to this version's schema.

    Raises:
        store.SchemaTooNew: a newer cabildo wrote it.
    """
    with _open(path) as conn:
        conn.row_factory = sqlite3.Row
        store._set_up(conn)


def copy(source: Path, dest: Path) -> None:
    """A consistent copy of a database that may be in use."""
    with _open(source) as src, _open(dest) as out:
        src.backup(out)
    os.chmod(dest, 0o600)


def keep_folder(path: Path, roots: tuple[str, ...], session_ids: set[str]) -> None:
    """Cut a copy of the bus database down to the sessions of one folder.

    A session belongs to the folder when its transcript does (``session_ids``) or its ``cwd`` is
    the folder or below it. The file is vacuumed, so removed rows are not left in free pages.
    """
    upgrade(path)
    with _open(path) as conn:
        conn.execute("CREATE TEMP TABLE keep(id TEXT PRIMARY KEY)")
        inside = {
            sid
            for sid, cwd in conn.execute("SELECT session_id, cwd FROM sessions")
            if cwd and any(under(cwd, r) for r in roots)
        }
        conn.executemany("INSERT INTO keep(id) VALUES (?)", [(s,) for s in inside | session_ids])
        tables = _tables(conn)
        # the search index is built again from the rows that stay
        for name in ("know_fts", "know_docs", "know_cursor"):
            if name in tables:
                conn.execute(f"DROP TABLE {name}")
        tables = _tables(conn)
        for name in sorted(tables, key=lambda t: t in ("reads", "deliveries", "topics")):
            if name == "topics":
                where = (
                    "name IN (SELECT topic FROM messages WHERE topic IS NOT NULL "
                    "UNION SELECT topic FROM subscriptions)"
                )
            else:
                where = _FOLDER_ROWS.get(name)
            if where is None:
                conn.execute(f'DELETE FROM "{name}"')
            else:
                conn.execute(f'DELETE FROM "{name}" WHERE NOT COALESCE(({where}), 0)')
        conn.commit()
        conn.execute("VACUUM")


def fit_to_machine(path: Path, remap: Remap) -> None:
    """Change a copy of the bus database for the machine it is imported on.

    Paths under a moved folder get the new one. Nothing of the old machine still runs, so sessions
    are ended, locks dropped, and a queued action (a push, a spawn) expires.
    """
    from . import intents

    upgrade(path)
    with _open(path) as conn:
        tables = _tables(conn)
        if remap.moves:
            for table in tables:
                if table.startswith("know_"):
                    continue
                for column in _columns(conn, table):
                    if column in _PATH_COLUMNS:
                        _move_column(conn, table, column, remap)
            # read positions are byte offsets, and the moved transcripts have new lengths
            conn.execute("DELETE FROM usage_cursors")
            conn.execute("DELETE FROM ingest_cursors")
        conn.execute("UPDATE sessions SET status='ended', claude_pid=NULL, owner_pid=NULL")
        conn.execute("DELETE FROM claims")
        conn.execute("DELETE FROM conditions")
        conn.execute("DELETE FROM condition_deliveries")
        queued = "SELECT id FROM intents WHERE status IN ('pending','running')"
        for (intent_id,) in conn.execute(queued).fetchall():
            intents.end(conn, intent_id, "expired", result=None, now=time.time())
        conn.execute("UPDATE spawns SET status='ended' WHERE status IN ('launched','registered')")
        conn.execute("UPDATE spawns SET pid=NULL")
        conn.execute("UPDATE restarts SET status='failed' WHERE status='running'")
        conn.execute(
            "UPDATE tool_requests SET status='failed' "
            "WHERE status IN ('queued','waiting_person','running')"
        )
        conn.commit()


def _move_column(conn: sqlite3.Connection, table: str, column: str, remap: Remap) -> None:
    query = f'SELECT DISTINCT "{column}" FROM "{table}" WHERE "{column}" IS NOT NULL'
    for (value,) in conn.execute(query).fetchall():
        if not isinstance(value, str):
            continue
        # usage_messages.project is the transcript folder's name, not a path
        named = table == "usage_messages" and column == "project"
        new = remap.folder_name(value, None) if named else remap.path(value)
        if new != value:
            conn.execute(
                f'UPDATE OR IGNORE "{table}" SET "{column}"=? WHERE "{column}"=?', (new, value)
            )


def replace(source: Path, dest: Path) -> None:
    """Overwrite ``dest`` with ``source`` through the backup API, safe while it is open."""
    with _open(source) as src, _open(dest) as out:
        src.backup(out)


def merge(source: Path, dest: Path) -> int:
    """Add to ``dest`` the rows of ``source`` it does not have. Returns how many; changes none."""
    upgrade(source)
    upgrade(dest)
    with _open(source) as src, _open(dest) as out:
        src.row_factory = sqlite3.Row
        have = set(_tables(out))
        before = out.total_changes
        with out:
            ids = _merge_messages(src, out)
            for table in _SAME_KEY:
                if table in have:
                    _insert(src, out, table, skip=("id",))
            for table, key in _LOCAL_ID.items():
                if table in have:
                    _insert(src, out, table, skip=("id",), key=key)
            for table in ("reads", "deliveries"):
                _merge_receipts(src, out, table, ids)
        return out.total_changes - before


def _insert(
    src: sqlite3.Connection,
    out: sqlite3.Connection,
    table: str,
    *,
    skip: tuple[str, ...],
    key: tuple[str, ...] = (),
) -> None:
    mine = set(_columns(out, table))
    columns = [c for c in _columns(src, table) if c in mine]
    if not columns:
        return
    if "id" in columns:
        columns = [c for c in columns if c not in skip]
    names = ", ".join(f'"{c}"' for c in columns)
    marks = ", ".join("?" for _ in columns)
    seen: set[tuple[object, ...]] = set()
    if key:
        keys = ", ".join(f'"{c}"' for c in key)
        seen = {tuple(r) for r in out.execute(f'SELECT {keys} FROM "{table}"')}
    for row in src.execute(f'SELECT * FROM "{table}"'):
        if key and tuple(row[c] for c in key) in seen:
            continue
        out.execute(
            f'INSERT OR IGNORE INTO "{table}" ({names}) VALUES ({marks})',
            [row[c] for c in columns],
        )


def _merge_messages(src: sqlite3.Connection, out: sqlite3.Connection) -> dict[int, int]:
    """Add the missing messages. Returns the source id of every message to its id in ``out``."""
    here = {guid: mid for mid, guid in out.execute("SELECT id, guid FROM messages")}
    columns = [c for c in _columns(src, "messages") if c != "id" and c in _columns(out, "messages")]
    names = ", ".join(columns)
    marks = ", ".join("?" for _ in columns)
    ids: dict[int, int] = {}
    for row in src.execute("SELECT * FROM messages ORDER BY id"):
        guid = row["guid"]
        if guid not in here:
            cur = out.execute(
                f"INSERT INTO messages ({names}) VALUES ({marks})", [row[c] for c in columns]
            )
            here[guid] = cur.lastrowid or 0
        ids[row["id"]] = here[guid]
    return ids


def _merge_receipts(
    src: sqlite3.Connection, out: sqlite3.Connection, table: str, ids: dict[int, int]
) -> None:
    for row in src.execute(f"SELECT * FROM {table}"):
        mid = ids.get(row["message_id"])
        if mid is None:
            continue
        columns = row.keys()
        values = [mid if c == "message_id" else row[c] for c in columns]
        marks = ", ".join("?" for _ in columns)
        out.execute(
            f"INSERT OR IGNORE INTO {table} ({', '.join(columns)}) VALUES ({marks})", values
        )
