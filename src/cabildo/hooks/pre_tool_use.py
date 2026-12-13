#!/usr/bin/env python3
"""PreToolUse hook: enforce claims at the tool-call boundary.

The claims table is advisory — agents honor it by convention. This hook is the
convention's teeth: a `git push` while another session holds push:<project>, or
an edit to a file another session holds file:<path> on, is denied with a reason
naming the holder. The denied agent sees the reason and can negotiate on the
bus instead of clobbering in-flight work. All decision logic lives in
cabildo.guard; this script is only plumbing.
"""

from __future__ import annotations

import json

from cabildo.hooks._common import read_input


def _ask_person(data: dict, session_id: str, tool_name: str, tool_input: dict) -> None:
    """Answer ``ask`` for a tool call that only a person may allow (``guard_kinds``).

    The call is judged by what it does, so an agent cannot lower it by how it describes the
    action. A failure here never stops a tool call.
    """
    try:
        from cabildo import config, guard_kinds, metrics

        cwd = str(data.get("cwd") or "")
        mode = config.approvals_guard(cwd or None)
        if mode == "off":
            return
        found = guard_kinds.classify(tool_name, tool_input, cwd)
        if found is None:
            return
        metrics.event(
            "approval_guard", found.kind.value, session_id=session_id, detail=f"{mode}:{tool_name}"
        )
        if mode == "ask":
            print(
                json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "permissionDecision": "ask",
                            "permissionDecisionReason": found.reason,
                        }
                    }
                )
            )
    except Exception:  # a guard that crashes must not take the session down with it
        return


def main() -> None:
    data = read_input()
    session_id = data.get("session_id")
    tool_name = data.get("tool_name")
    if not session_id or not tool_name:
        return

    from cabildo import guard, store

    tool_input = data.get("tool_input") or {}
    conn = store.connect()
    try:
        store.touch(conn, session_id, cwd=data.get("cwd"))
        denial = guard.deny_decision(conn, session_id, tool_name, tool_input)
        row = store.get_session(conn, session_id) if denial else None
    finally:
        conn.close()

    if denial is None:
        _ask_person(data, session_id, tool_name, tool_input)
        return
    reason = denial.reason
    from cabildo import metrics

    metrics.event(
        metrics.DENY,
        denial.rule,
        session_id=session_id,
        project=row["project_name"] if row else None,
        detail=str(tool_name),
    )
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }
        )
    )
