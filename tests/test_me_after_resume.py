"""The MCP server of a resumed conversation finds its own id, not a temporary ``pid-`` one."""

from __future__ import annotations

import pytest

from cabildo import mcp_server, procs, store


@pytest.fixture
def second_process(conn, monkeypatch):
    """Process 4242 runs ``claude --resume abc``; the first process has the bus row."""
    store.register_session(conn, "abc", cwd="/w", claude_pid=1111)
    monkeypatch.delenv("CABILDO_TAG", raising=False)
    monkeypatch.delenv("CABILDO_SESSION_ID", raising=False)
    monkeypatch.setattr(mcp_server, "_client", lambda: "claude")
    monkeypatch.setattr(mcp_server, "_owner_pid", lambda _c: 4242)
    monkeypatch.setattr(procs, "cmdline", lambda _p: "claude --resume abc")
    return conn


def test_a_hand_resume_is_known_before_its_first_hook(second_process):
    assert mcp_server._me(second_process) == "abc"
    assert store.get_session(second_process, "pid-4242") is None


def test_a_temporary_row_does_not_win_over_the_conversation(conn):
    store.register_session(conn, "abc", cwd="/w", claude_pid=4242)
    store.register_session(conn, "pid-4242", cwd="/w", claude_pid=4242)

    assert store.session_for_pid(conn, 4242) == "abc"
