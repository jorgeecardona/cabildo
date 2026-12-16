"""Notify senders when their DM target has no running process.

The daemon calls ``notify_waiting_senders`` in its keep thread when a workspace is
open. For each message waiting (unread) in a session with no process, it sends one
daemon DM to the original sender, recorded via ``reply_to`` so it is never repeated
for the same message.
"""

from __future__ import annotations

import sqlite3
import time
from typing import Any

from . import procs, store

_DAEMON_SESSION = "daemon"
_DAEMON_HANDLE = "daemon"


def notify_waiting_senders() -> None:
    """Send one daemon DM per sender for each of their messages stuck in a no-process inbox.

    Creates its own connection so the daemon keep thread can call it like any other tick.
    """
    from .roles_keep import workspace_open

    if not workspace_open():
        return

    conn = store.connect()
    try:
        _notify(conn)
    finally:
        conn.close()


def _notify(conn: sqlite3.Connection) -> None:
    """Core logic, exposed for testing."""
    rows = conn.execute(
        "SELECT m.id, m.guid, m.from_session, m.from_handle, m.to_session, m.created_at, "
        "       s.claude_pid, s.owner_pid, s.client, s.last_seen_at, s.handle as to_handle "
        "FROM messages m "
        "JOIN sessions s ON s.session_id = m.to_session "
        "WHERE m.to_session IS NOT NULL "
        "  AND s.status = 'active' "
        "  AND NOT EXISTS (SELECT 1 FROM reads r WHERE r.message_id = m.id AND r.session_id = m.to_session) "
        "  AND NOT EXISTS ("
        "        SELECT 1 FROM messages w "
        "        WHERE w.from_session = ? AND w.reply_to = m.guid"
        "  ) "
        "ORDER BY m.from_session, m.created_at",
        (_DAEMON_SESSION,),
    ).fetchall()

    # Group by (from_session, to_session): one DM per sender per stuck inbox.
    pending: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        to_sid = str(row["to_session"])
        client = str(row["client"] or "")
        if client.startswith(store.REMOTE_PREFIX):
            continue
        if row["owner_pid"] is None:
            continue
        claude_pid = row["claude_pid"]
        alive = procs._alive(int(claude_pid)) if claude_pid else False
        if alive:
            continue
        from_sid = str(row["from_session"] or "")
        if not from_sid or from_sid == _DAEMON_SESSION:
            continue
        key = (from_sid, to_sid)
        pending.setdefault(key, []).append(
            {
                "id": row["id"],
                "guid": row["guid"],
                "to_handle": row["to_handle"],
                "last_seen_at": row["last_seen_at"],
            }
        )

    for (from_sid, to_sid), msgs in pending.items():
        handle = msgs[0]["to_handle"] or to_sid[:8]
        last_seen = float(msgs[0]["last_seen_at"] or 0)
        hours_ago = round((time.time() - last_seen) / 3600, 1) if last_seen else 0.0
        ids = ", ".join(str(m["id"]) for m in msgs)
        body = (
            f"@{handle} has no process (last seen {hours_ago} h ago) and has "
            f"{len(msgs)} message(s) waiting (id{'s' if len(msgs) > 1 else ''}: {ids}). "
            "It reads them only when resumed. Send with wake=true to resume it."
        )
        first_guid = msgs[0]["guid"]
        from_row = store.get_session(conn, from_sid)
        project = str((from_row["project"] if from_row else None) or "") or None
        store.post_message(
            conn,
            from_session=_DAEMON_SESSION,
            from_handle=_DAEMON_HANDLE,
            body=body,
            to_session=from_sid,
            reply_to=first_guid,
            project=project,
            urgent=False,
            auto=True,
        )
