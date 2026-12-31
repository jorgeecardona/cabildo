#!/usr/bin/env python3
"""Interrupt hook: a person pressed Esc, so the session is idle (``Stop`` does not fire then).

It injects nothing.
"""

from __future__ import annotations

import contextlib

from cabildo.hooks._common import read_input


def main() -> None:
    data = read_input()
    session_id = data.get("session_id")
    if not session_id:
        return
    from cabildo import store

    conn = store.connect()
    try:
        with contextlib.suppress(Exception):  # it never stops the hook
            from cabildo import lifetime_store

            lifetime_store.interrupted(conn, session_id)
    finally:
        conn.close()
