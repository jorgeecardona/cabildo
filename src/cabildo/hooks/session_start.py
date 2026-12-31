#!/usr/bin/env python3
"""SessionStart hook: register this session in the bus and bind session_id to
the owning claude PID (the rendezvous the MCP server later reads), then inject a
status banner naming other active agents and any active locks.
"""

from __future__ import annotations

import contextlib
import os
import time

from cabildo.hooks._common import emit_context, read_input


def main() -> None:
    data = read_input()
    session_id = data.get("session_id")
    if not session_id:
        return
    cwd = data.get("cwd") or os.getcwd()

    from cabildo import notify, store
    from cabildo.context import git_project, resolve_claude_pid

    root, name = git_project(cwd)
    pid = resolve_claude_pid()
    conn = store.connect()
    try:
        store.register_session(
            conn,
            session_id,
            cwd=cwd,
            project=root,
            project_name=name,
            claude_pid=pid,
            tag=os.environ.get("CABILDO_TAG"),
        )
        second = ""
        try:
            from cabildo import lifetime_store

            lifetime_store.seen(conn, session_id, pid)
            if data.get("source") == "clear":
                with contextlib.suppress(Exception):
                    from cabildo import creation_store

                    creation_store.cleared(conn, session_id, pid)
            second = lifetime_store.warning(conn, session_id, pid)
            from cabildo import in_use

            alone = len(lifetime_store.processes(conn, session_id)) < 2
            if alone and in_use.headless(pid):  # a ``claude -p`` task is not a session to resume
                lifetime_store.stop_resuming(conn, session_id)
            if data.get("source") != "compact":  # a compact can happen in the middle of a turn
                lifetime_store.turn(conn, session_id, "rest")
        except Exception:
            pass  # the hook still registers the session and prints its banner
        role = (os.environ.get("CABILDO_ROLE") or "").strip()
        refused = None
        handed = ""
        if not role and data.get("source") == "clear":
            # /clear gives the same Claude process a new session id: the process is the link
            before = store.replaced_session(conn, session_id, pid)
            if before is not None:
                from cabildo import handoff

                role = before["role"]
                handed = handoff.text(conn, before, time.time())
        if role:
            from cabildo import config

            found = config.resolve_role(role, cwd, name)
            text = found.text if found else None
            refused = store.take_role(conn, session_id, role, text)
        parent = os.environ.get("CABILDO_PARENT")  # set by an older cabildo
        with contextlib.suppress(Exception):
            from cabildo import creation_store

            parent = creation_store.creator_of(conn, session_id) or parent
        if refused and parent and data.get("source") == "startup":
            store.post_message(
                conn,
                from_session=session_id,
                from_handle=None,
                to_session=parent,
                body=f"The session you started does not have the role {role}. {refused}",
                urgent=True,
            )
        banner = notify.session_banner(conn, session_id)
        if second:
            banner += f"\n{second}"
        if refused:
            banner += f"\n⚠ cabildo: the role {role} was not applied. {refused}"
        elif handed:
            banner += f"\n{handed}"
        if role and not refused:
            banner += f"\ncabildo gave you the role {role}. Do not call set_role for it."
    finally:
        conn.close()
    emit_context("SessionStart", banner, system=second)
