#!/usr/bin/env python3
"""Interrupt hook: a person pressed Esc, so the session is idle (``Stop`` does not fire then).

It injects nothing.
"""

from __future__ import annotations

from cabildo.hooks._common import observe, read_input


def main() -> None:
    data = read_input()
    session_id = data.get("session_id")
    if not session_id:
        return
    from cabildo import store

    conn = store.connect()
    try:
        observe(conn, session_id, "rest")
    finally:
        conn.close()
