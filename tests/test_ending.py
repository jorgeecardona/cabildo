"""``ending``: a session ends itself, through the host or with SIGTERM."""

from __future__ import annotations

import os
import signal
import subprocess

import pytest

from cabildo import config, ending, host, mcp_server, restart, store
from tests.conftest import make_session


@pytest.fixture
def me(conn, monkeypatch):
    make_session(conn, "me", claude_pid=os.getpid())
    monkeypatch.setattr(ending, "_is_claude", lambda _pid: True)
    monkeypatch.setattr(restart, "hosted", lambda _row: None)
    monkeypatch.setattr(mcp_server, "_me", lambda _conn: "me")
    return conn


def test_an_unhosted_session_ends_with_a_signal(me) -> None:
    got = ending.ask(me, "me", spawn=False)
    assert (got.session_id, got.how, got.pid, got.warning) == ("me", "signal", os.getpid(), "")


def test_a_hosted_session_ends_through_the_host(me, monkeypatch) -> None:
    rec = host.Record(
        id="h1", pid=os.getpid(), cwd="/w", command=("claude",), started_at=1.0, rows=24, cols=80
    )
    monkeypatch.setattr(restart, "hosted", lambda _row: rec)
    assert ending.ask(me, "me", spawn=False).how == "host"


def test_a_session_with_no_known_claude_process_is_refused(conn, monkeypatch) -> None:
    make_session(conn, "me", claude_pid=0)
    with pytest.raises(ending.Refused, match="which Claude process"):
        ending.ask(conn, "me", spawn=False)
    make_session(conn, "other", claude_pid=os.getpid())
    monkeypatch.setattr(ending, "_is_claude", lambda _pid: False)  # a pid that is not Claude
    with pytest.raises(ending.Refused, match="which Claude process"):
        ending.ask(conn, "other", spawn=False)


def test_an_unregistered_session_is_refused(conn) -> None:
    with pytest.raises(ending.Refused, match="not registered"):
        ending.ask(conn, "nobody", spawn=False)


def test_a_kept_role_with_autostart_warns_that_the_daemon_starts_it_again(me, monkeypatch) -> None:
    store.take_role(me, "me", "pm")
    monkeypatch.setattr(config, "roles_autostart", lambda *_a, **_k: True)
    monkeypatch.setattr(
        config, "role_specs", lambda *_a, **_k: {"pm": config.Role("pm", "Needs.", max=1, keep=1)}
    )
    assert "starts a session for it again" in ending.ask(me, "me", spawn=False).warning
    monkeypatch.setattr(config, "roles_autostart", lambda *_a, **_k: False)
    assert ending.ask(me, "me", spawn=False).warning == ""


def test_the_worker_waits_then_hangs_up_in_the_host(monkeypatch) -> None:
    calls: list[object] = []
    monkeypatch.setattr(ending.host_client, "kill_session", lambda hid: calls.append(("kill", hid)))
    ending.run(os.getpid(), "h1", sleep=lambda s: calls.append(("sleep", s)))
    assert calls == [("sleep", ending.GRACE), ("kill", "h1")]


def test_the_worker_sends_sigterm_to_a_claude_process(monkeypatch) -> None:
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(ending, "_is_claude", lambda _pid: True)
    monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(restart, "_alive", lambda _pid: True)
    ending.run(4242, "", sleep=lambda _s: None)
    assert sent == [(4242, signal.SIGTERM)]


def test_the_worker_does_not_signal_a_process_that_is_not_claude(monkeypatch) -> None:
    sent: list[int] = []
    monkeypatch.setattr(ending, "_is_claude", lambda _pid: False)
    monkeypatch.setattr(os, "kill", lambda pid, _sig: sent.append(pid))
    monkeypatch.setattr(restart, "_alive", lambda _pid: True)
    ending.run(4242, "", sleep=lambda _s: None)
    assert sent == []


def test_ask_starts_one_detached_worker(me, monkeypatch) -> None:
    started: list[list[str]] = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: started.append(cmd))
    ending.ask(me, "me")
    assert started[0][1:3] == ["-m", "cabildo.ending"] and started[0][3] == str(os.getpid())


def test_the_tool_returns_how_and_refuses_cleanly(conn, monkeypatch) -> None:
    make_session(conn, "me", claude_pid=0)
    monkeypatch.setattr(mcp_server, "_me", lambda _conn: "me")
    out = mcp_server.end_session()
    assert out["ok"] is False and "which Claude process" in out["error"]
