"""prompts.py: tell someone when a started session waits at a permission prompt.

The ``PermissionRequest`` hook puts the session in ``waiting`` (``lifetime_store``), the next
hook of that session takes it out, and the daemon reports one that is still there after ``REPORT_AFTER`` seconds: a message to the agent
that started the session and a desktop notification to the person. Only sessions the session host
owns are reported; a person sits at any other one.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from . import creation_store, host, lifetime_store, store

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
    lifetime_store.wait(conn, session_id, detail)


def ran(conn: sqlite3.Connection, session_id: str, event: Mapping[str, Any]) -> None:
    """A tool ran. The session works again when it is the one the prompt asked about.

    Another tool call of the same turn can finish while the prompt is still open, so only a
    matching one counts. A denied prompt is left by the end of the turn. No write when the
    session was not waiting: this runs on every tool call.
    """
    if detail_of(conn, session_id) == describe(event):
        lifetime_store.turn(conn, session_id, "prompt")


def detail_of(conn: sqlite3.Connection, session_id: str) -> str:
    """The prompt the session waits at, or ``""``."""
    return lifetime_store.waits_for(conn, session_id)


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
        "SELECT w.conversation AS session_id, w.waits_for AS detail, w.waits_since AS since, "
        "s.claude_pid FROM life_sessions w JOIN sessions s ON s.session_id = w.conversation "
        "WHERE w.ended_at IS NULL AND w.state = 'waiting' AND w.told_at IS NULL "
        "AND w.waits_since <= ? AND s.status = 'active'",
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
        starter = creation_store.report_to(conn, row["session_id"], record_.parent)
        if starter:
            store.post_message(
                conn,
                from_session=row["session_id"],
                from_handle=None,
                to_session=starter,
                body=body,
                urgent=True,
            )
        notify(f"{name} waits for permission", body)
        lifetime_store.told(conn, row["session_id"], when)
        told += 1
    return told


def report_interrupts(
    conn: sqlite3.Connection, hosted: Iterable[host.Record], now: float | None = None
) -> int:
    """Tell the creator of each hosted session that stayed idle ``REPORT_AFTER`` seconds after
    Esc, once for each interrupt (ATTN-11). Nothing continues the session by itself.

    Returns how many were reported.
    """
    when = time.time() if now is None else now
    rows = conn.execute(
        "SELECT w.conversation AS session_id, w.interrupted_at AS since, s.claude_pid "
        "FROM life_sessions w JOIN sessions s ON s.session_id = w.conversation "
        "WHERE w.ended_at IS NULL AND w.state = 'idle' AND w.interrupted_at <= ? "
        "AND s.status = 'active'",
        (when - REPORT_AFTER,),
    ).fetchall()
    records = {r.pid: r for r in hosted} if rows else {}
    told = 0
    for row in rows:
        record_ = records.get(row["claude_pid"])
        if record_ is None:
            continue
        starter = creation_store.report_to(conn, row["session_id"], record_.parent)
        if not starter:
            continue
        name = store.display_name(store.get_session(conn, row["session_id"]), row["session_id"])
        store.post_message(
            conn,
            from_session=row["session_id"],
            from_handle=None,
            to_session=starter,
            body=(
                f"{name} (host id {record_.id}, {record_.cwd}) stopped at an interrupt (Esc) "
                f"{int((when - row['since']) // 60)} min ago and got no new prompt. To continue "
                f'it, call sibling_send with id="{record_.id}" and a line of text.'
            ),
            urgent=True,
        )
        lifetime_store.set_interrupted(conn, row["session_id"], None)
        told += 1
    return told
