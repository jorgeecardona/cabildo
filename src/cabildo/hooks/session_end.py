#!/usr/bin/env python3
"""SessionEnd hook: mark the session ended and drop its advisory locks so a
finished agent never blocks the others. Injects nothing.
"""

from __future__ import annotations

from cabildo.hooks._common import read_input


def main() -> None:
    data = read_input()
    session_id = data.get("session_id")
    if not session_id:
        return

    from cabildo import in_use, store
    from cabildo.context import resolve_claude_pid

    conn = store.connect()
    try:
        try:
            from cabildo import lifetime_store

            if not lifetime_store.exited(conn, session_id, resolve_claude_pid(), clean=True):
                return  # another process runs this conversation: nothing of it ends
        except Exception:
            pass  # a gone process is also seen at the next resume
        try:
            from cabildo import minutes

            me = store.get_session(conn, session_id)
            if me:
                minutes.write_session(session_id, me["project"], me["project_name"])
        except Exception:
            pass  # minutas are best-effort; never block a session ending
        if data.get("reason") in in_use.PURPOSE:
            in_use.forget(conn, session_id)
        store.end_session(conn, session_id)
    finally:
        conn.close()
