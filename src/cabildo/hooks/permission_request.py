#!/usr/bin/env python3
"""PermissionRequest hook: record that the session waits at a permission prompt.

It prints nothing, so the prompt stays as it is. The daemon reports a prompt that nobody answers
(``cabildo.prompts``).
"""

from __future__ import annotations

from cabildo.hooks._common import read_input


def main() -> None:
    data = read_input()
    session_id = data.get("session_id")
    if not session_id:
        return

    from cabildo import prompts, store

    conn = store.connect()
    try:
        prompts.record(conn, session_id, prompts.describe(data))
    finally:
        conn.close()
