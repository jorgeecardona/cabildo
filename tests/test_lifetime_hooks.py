"""The hooks write what a session does: working, idle or waiting (LIFE-1)."""

from __future__ import annotations

import io
import json
import sys

import pytest

from cabildo import lifetime_store, store
from cabildo.hooks import (
    interrupt,
    permission_request,
    post_tool_use,
    prompt_submit,
    session_end,
    session_start,
    stop,
)

ID = "99999999-2222-3333-4444-555555555555"


@pytest.fixture
def hook(home, monkeypatch):
    def run(module, **event):
        data = {"session_id": ID, "cwd": str(home), **event}
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(data)))
        module.main()
        conn = store.connect()
        try:
            return conn.execute(
                "SELECT state, ended_at, role FROM life_sessions ORDER BY id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()

    return run


def test_the_hooks_write_working_idle_and_waiting(hook):
    tool = {"tool_name": "Bash", "tool_input": {"command": "make"}}
    assert hook(session_start, source="startup")["state"] == "idle"
    assert hook(prompt_submit)["state"] == "working"
    assert hook(permission_request, **tool)["state"] == "waiting"
    assert hook(post_tool_use, **tool)["state"] == "working"
    assert hook(stop)["state"] == "idle"
    assert hook(session_end)["ended_at"] is not None


def test_esc_leaves_the_session_idle(hook):
    hook(prompt_submit)
    assert hook(interrupt)["state"] == "idle"


def test_a_compact_does_not_change_the_state(hook):
    hook(prompt_submit)
    assert hook(session_start, source="compact")["state"] == "working"


def test_a_role_is_on_the_session(hook):
    hook(session_start, source="startup")
    conn = store.connect()
    store.set_role(conn, ID, "pm")
    assert conn.execute("SELECT role, holds_role FROM life_sessions").fetchone()[:] == ("pm", 1)
    store.set_role(conn, ID, None)
    assert conn.execute("SELECT role, holds_role FROM life_sessions").fetchone()[:] == ("", 0)
    conn.close()


def test_an_ended_session_takes_no_turn(hook):
    hook(session_start, source="startup")
    hook(session_end)
    conn = store.connect()
    lifetime_store.turn(conn, ID, "prompt")
    assert conn.execute("SELECT state FROM life_sessions").fetchone()[0] != "working"
    conn.close()
