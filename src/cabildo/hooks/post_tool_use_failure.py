#!/usr/bin/env python3
"""PostToolUseFailure hook: the tool a person approved ran and failed."""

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
        prompts.ran(conn, session_id, data)
    finally:
        conn.close()
