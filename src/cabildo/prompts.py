"""prompts.py: tell someone when a started session waits at a permission prompt.

The ``PermissionRequest`` hook records the prompt, the next hook of that session removes it, and
the daemon reports one that is still there after ``REPORT_AFTER`` seconds: a message to the agent
that started the session and a desktop notification to the person. Only sessions the session host
owns are reported; a person sits at any other one.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from . import host, store

REPORT_AFTER = 60.0  # seconds: a person who is at the terminal answers within this
_DETAIL_CHARS = 200
#: The input field that says what a tool is about to do.
_DETAIL_KEYS = ("command", "file_path", "url", "role", "to", "action", "prompt")


def describe(event: Mapping[str, Any]) -> str:
    """One line that names the prompt of a hook event: the tool and its main argument."""
    tool = str(event.get("tool_name") or "a tool")
    tool_input = event.get("tool_input")
    if not isinstance(tool_input, dict):
        return tool
    for key in _DETAIL_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return f"{tool}: {' '.join(value.split())[:_DETAIL_CHARS]}"
    return tool


def record(conn: sqlite3.Connection, session_id: str, detail: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO prompt_waits(session_id, detail, since, told_at) "
        "VALUES (?,?,?,NULL)",
        (session_id, detail, time.time()),
    )
    conn.commit()


def clear(conn: sqlite3.Connection, session_id: str) -> None:
    """The session moved on. No write when it was not waiting: this runs on every tool call."""
    if detail_of(conn, session_id):
        conn.execute("DELETE FROM prompt_waits WHERE session_id=?", (session_id,))
        conn.commit()


def ran(conn: sqlite3.Connection, session_id: str, event: Mapping[str, Any]) -> None:
    """A tool ran. Clear the wait when it is the one the prompt asked about.

    Another tool call of the same turn can finish while the prompt is still open, so only a
    matching one counts. A denied prompt is cleared by the end of the turn.
    """
    if detail_of(conn, session_id) == describe(event):
        clear(conn, session_id)


def detail_of(conn: sqlite3.Connection, session_id: str) -> str:
    """The prompt the session waits at, or ``""``."""
    row = conn.execute(
        "SELECT detail FROM prompt_waits WHERE session_id=?", (session_id,)
    ).fetchone()
    return row["detail"] if row else ""


def report(
    conn: sqlite3.Connection,
    hosted: Iterable[host.Record],
    notify: Callable[[str, str], object],
    now: float | None = None,
) -> int:
    """Report every hosted session that has waited ``REPORT_AFTER`` seconds, once.

    Returns how many were reported.
    """
    when = time.time() if now is None else now
    rows = conn.execute(
        "SELECT w.session_id, w.detail, w.since, s.claude_pid FROM prompt_waits w "
        "JOIN sessions s ON s.session_id = w.session_id "
        "WHERE w.told_at IS NULL AND w.since <= ? AND s.status = 'active'",
        (when - REPORT_AFTER,),
    ).fetchall()
    records = {r.pid: r for r in hosted} if rows else {}
    told = 0
    for row in rows:
        record_ = records.get(row["claude_pid"])
        if record_ is None:
            continue
        name = store.display_name(store.get_session(conn, row["session_id"]), row["session_id"])
        body = (
            f"{name} (host id {record_.id}, {record_.cwd}) waits at a permission prompt for "
            f"{int((when - row['since']) // 60)} min: {row['detail']}. "
            f"A person answers it in a terminal with `cabildo attach {record_.id}`."
        )
        if record_.parent:
            store.post_message(
                conn,
                from_session=row["session_id"],
                from_handle=None,
                to_session=record_.parent,
                body=body,
                urgent=True,
            )
        notify(f"{name} waits for permission", body)
        conn.execute(
            "UPDATE prompt_waits SET told_at=? WHERE session_id=?", (when, row["session_id"])
        )
        conn.commit()
        told += 1
    return told
