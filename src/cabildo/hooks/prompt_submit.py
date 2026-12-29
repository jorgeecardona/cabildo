#!/usr/bin/env python3
"""UserPromptSubmit hook: refresh liveness + re-assert the PID rendezvous, then
inject a compact unread notice (only when there is something unread). This is
the passive "you have mail" delivery that runs on every user turn.
"""

from __future__ import annotations

import os

from cabildo.hooks._common import emit_context, read_input


def _context_line(conn, session_id: str, data: dict, cwd: str, project: str) -> str | None:
    """The large-context warning for this prompt, or None."""
    from cabildo import config, notify, transcript

    path = data.get("transcript_path")
    limit, interval = config.context_warning(cwd, project)
    if not path or limit <= 0:
        return None
    return notify.context_text(conn, session_id, transcript.context_tokens(path), limit, interval)


def main() -> None:
    data = read_input()
    session_id = data.get("session_id")
    if not session_id:
        return
    cwd = data.get("cwd") or os.getcwd()

    from cabildo import config, notify, store
    from cabildo.context import git_project, resolve_claude_pid

    root, name = git_project(cwd)
    pid = resolve_claude_pid()
    from cabildo import prompts

    conn = store.connect()
    try:
        prompts.clear(conn, session_id)
        # Idempotent: keeps last_seen fresh and re-binds pid->session_id in case
        # SessionStart was missed (e.g. hook added mid-session).
        store.register_session(
            conn,
            session_id,
            cwd=cwd,
            project=root,
            project_name=name,
            claude_pid=pid,
            tag=os.environ.get("CABILDO_TAG"),
        )
        # Conditions too: a turn that never makes a tool call would otherwise
        # never reach PostToolUse, and "the machine is out of RAM" is exactly
        # the kind of thing the user's next instruction depends on.
        # A turn the push plugin started gets the mail itself, not a pointer to it.
        wake = notify.is_wake_prompt(str(data.get("prompt") or ""))
        mail = notify.wake_preview_text(conn, session_id) if wake else None
        line = notify._join(
            mail or notify.unread_line(conn, session_id),
            notify.condition_text(conn, session_id),
            notify.timeline_text(conn, session_id, config.timeline_interval(cwd)),
            _context_line(conn, session_id, data, cwd, name),
        )
    finally:
        conn.close()
    emit_context("UserPromptSubmit", line)
