"""The sessions in use, by folder, so that opening cabildo there resumes them (SWITCH-20).

The daemon writes each running Claude session to ``in_use`` every few seconds. Nothing has to
happen at shutdown, so a power loss keeps the list too. A session ended on purpose is marked
``ended``; one whose process just went away is not. When a workspace starts, the rows below its
folder that have no process are resumed with ``claude --resume``, one at a time, in the session
host, with no prompt. ``in_use_model`` is one row.
"""

from __future__ import annotations

import contextlib
import shutil
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import config, ending, host_client, lifetime_store, procs, restart, store, transcript

KEEP_DAYS = 30  # a row not seen for this long is not resumed
IDLE_DAYS = 2  # a running session with no turn for this long leaves the list
# The reasons of Claude's SessionEnd hook that mean the person ended the session.
PURPOSE = ("prompt_input_exit", "clear", "logout")


@dataclass(frozen=True)
class Session:
    """A running session: the conversation, where it runs, and its Claude process."""

    session_id: str
    cwd: str
    project: str
    role: str
    pid: int


@dataclass(frozen=True)
class Record:
    """One row of ``in_use``."""

    session_id: str
    cwd: str
    project: str
    role: str
    pid: int


def _claude_runs(pid: int) -> bool:
    return pid > 0 and restart._alive(pid) and ending._is_claude(pid)


def _headless(pid: int) -> bool:
    """Whether ``pid`` is a ``claude -p`` run: a task, not a session to resume."""
    try:
        args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    return b"-p" in args or b"--print" in args


def running(conn: sqlite3.Connection, runs: Callable[[int], bool] = _claude_runs) -> list[Session]:
    """The interactive Claude sessions of this machine, the newest id of each process."""
    rows = conn.execute(
        "SELECT session_id, cwd, project, role, claude_pid FROM sessions "
        "WHERE status='active' AND client='claude' AND claude_pid > 0 ORDER BY last_seen_at DESC"
    ).fetchall()
    found: dict[int, Session] = {}
    for r in rows:
        pid = int(r["claude_pid"])
        if pid not in found and runs(pid) and not _headless(pid):
            found[pid] = Session(
                r["session_id"], r["cwd"] or "", r["project"] or "", r["role"] or "", pid
            )
    return list(found.values())


def idle(session_id: str, now: float | None = None) -> bool:
    """Whether the conversation had no turn for ``IDLE_DAYS``, or has no transcript.

    Claude writes the transcript only on a turn, so its age is the time without one.
    """
    path = next(transcript.transcript_root().glob(f"*/{session_id}.jsonl"), None)
    if path is None:
        return True
    return (time.time() if now is None else now) - path.stat().st_mtime > IDLE_DAYS * 86400


def see(
    conn: sqlite3.Connection,
    sessions: list[Session],
    now: float | None = None,
    stale: Callable[[str], bool] = lambda _sid: False,
) -> None:
    """List each running session. A row ended on purpose is listed again by a new process.

    A ``stale`` one is taken off the list instead.
    """
    when = time.time() if now is None else now
    old = {s.session_id for s in sessions if stale(s.session_id)}
    conn.executemany("DELETE FROM in_use WHERE session_id=? AND ended=0", [(sid,) for sid in old])
    sessions = [s for s in sessions if s.session_id not in old]
    conn.executemany(
        "INSERT INTO in_use (session_id, cwd, project, role, pid, seen_at, ended) "
        "VALUES (?,?,?,?,?,?,0) ON CONFLICT (session_id) DO UPDATE SET "
        "cwd=excluded.cwd, project=excluded.project, role=excluded.role, "
        "seen_at=excluded.seen_at, "
        "ended=CASE WHEN in_use.pid=excluded.pid THEN in_use.ended ELSE 0 END, pid=excluded.pid",
        [(s.session_id, s.cwd, s.project, s.role, s.pid, when) for s in sessions],
    )
    conn.commit()


def forget(conn: sqlite3.Connection, *session_ids: str) -> None:
    """These conversations were ended on purpose: do not resume them."""
    for sid in filter(None, session_ids):
        row = store.get_session(conn, sid)
        pid = int(row["claude_pid"] or 0) if row is not None else 0
        conn.execute(
            "INSERT INTO in_use (session_id, cwd, project, role, pid, seen_at, ended) "
            "VALUES (?,'','','',?,?,1) ON CONFLICT (session_id) DO UPDATE SET ended=1",
            (sid, pid, time.time()),
        )
    conn.commit()
    for sid in filter(None, session_ids):
        with contextlib.suppress(ImportError):  # a wrong musil does not stop the list (REL-13)
            lifetime_store.stop_resuming(conn, sid)


def forget_quietly(*session_ids: str) -> None:
    """``forget`` for a caller that must go on when the bus cannot be read."""
    try:
        conn = store.connect()
        try:
            forget(conn, *session_ids)
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        pass


def tick() -> None:
    """One pass of the daemon. Never raises."""
    try:
        conn = store.connect()
        try:
            see(conn, running(conn), stale=idle)
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        pass


def _below(path: str, folder: str) -> bool:
    return bool(path) and Path(path).resolve().is_relative_to(Path(folder).resolve())


def alive(r: Record) -> bool:
    """Whether a process runs the conversation of this row."""
    return procs.resumes(r.session_id) or _claude_runs(r.pid)


def pending(
    conn: sqlite3.Connection, folder: str, runs: Callable[[Record], bool] = alive
) -> list[Record]:
    """The sessions to resume when a workspace starts in ``folder``.

    A row counts when its folder, or its repo (a worktree can be elsewhere), is ``folder`` or
    below it, and no process runs it.
    """
    rows = conn.execute(
        "SELECT session_id, cwd, project, role, pid FROM in_use "
        "WHERE ended=0 AND seen_at > ? ORDER BY seen_at DESC, session_id",
        (time.time() - KEEP_DAYS * 86400,),
    ).fetchall()
    found = [Record(**dict(r)) for r in rows]
    return [
        r for r in found if (_below(r.cwd, folder) or _below(r.project, folder)) and not runs(r)
    ]


def pending_roles(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    """``(repo, role)`` of each session that waits to be resumed."""
    rows = conn.execute(
        "SELECT session_id, cwd, project, role, pid FROM in_use WHERE ended=0 AND role <> ''"
    ).fetchall()
    return {(r["project"], r["role"]) for r in rows if not alive(Record(**dict(r)))}


def drop_full_roles(conn: sqlite3.Connection, session_id: str) -> list[str]:
    """Take from a session the roles that live sessions already fill (SWITCH-21)."""
    row = store.get_session(conn, session_id)
    if row is None:
        return []
    project = row["project_name"] or ""
    dropped: list[str] = []
    for key in sorted(store.held_roles(conn, session_id)):
        spec = config.resolve_role(key, row["cwd"], project)
        if spec is None or spec.max <= 0:
            continue
        holders = store.role_holders(conn, key, project, ids=[session_id])
        if len(holders) < spec.max:
            continue
        if store.role_key(row["role"] or "") == key:
            store.set_role(conn, session_id, None)
        for tag in store.tags_of(conn, session_id):
            if store.role_key(tag) == key:
                meta = conn.execute(
                    "SELECT meta_key FROM session_tags WHERE session_ids LIKE ? "
                    "ORDER BY id DESC LIMIT 1",
                    (f'%"{session_id}"%',),
                ).fetchone()
                store.log_tag_change(conn, meta["meta_key"], [session_id], tag, "remove", None)
        dropped.append(key)
    return dropped


def start_resumed(
    session_id: str,
    cwd: str,
    prompt: str = "",
    command: Callable[..., tuple[str, ...]] | None = None,
    start: Callable[..., object] | None = None,
) -> str:
    """Run ``claude --resume`` in the session host. Returns why it did not start, or ``""``.

    ``command`` adds the launch flags of the workspace. With no ``prompt`` the session waits.
    """
    if not Path(cwd).is_dir():
        return f"its folder is gone: {cwd}"
    if not next(transcript.transcript_root().glob(f"**/{session_id}.jsonl"), None):
        return "it has no transcript"
    claude = shutil.which("claude") or "claude"
    cmd = (command or (lambda *a: a))(claude, "--resume", session_id)
    try:
        (start or host_client.start_session)(
            [*cmd, prompt] if prompt else list(cmd),
            cwd=cwd,
            env=host_client.clean_env(),
            keep=True,
        )
    except host_client.Refused as exc:
        return str(exc)
    return ""
