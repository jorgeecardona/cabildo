"""A hosted session that waits at a permission prompt is reported to who started it."""

from __future__ import annotations

import io
import json
import sys

from cabildo import host, prompts, store
from cabildo.hooks import permission_request, post_tool_use


def _hook(module, event, monkeypatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    module.main()


def _child(conn, pid=4242):
    store.register_session(conn, "child", cwd="/x", project="/x", project_name="x", claude_pid=pid)
    return host.Record("h1", "/x", ("claude",), pid, 24, 80, 0.0, parent="boss")


def test_a_prompt_is_reported_to_the_parent_once(home, monkeypatch):
    conn = store.connect()
    record = _child(conn)
    event = {"session_id": "child", "tool_name": "Bash", "tool_input": {"command": "rm -r x"}}
    _hook(permission_request, event, monkeypatch)
    seen: list[str] = []
    later = prompts.time.time() + prompts.REPORT_AFTER + 1
    assert prompts.report(conn, [record], lambda s, b: seen.append(b), now=later - 30) == 0
    assert prompts.report(conn, [record], lambda s, b: seen.append(b), now=later) == 1
    assert prompts.report(conn, [record], lambda s, b: seen.append(b), now=later) == 0
    body = conn.execute("SELECT body, urgent FROM messages WHERE to_session='boss'").fetchone()
    assert "Bash: rm -r x" in body["body"] and body["urgent"]
    assert "h1" in seen[0]


def test_an_answered_prompt_is_not_reported(home, monkeypatch):
    conn = store.connect()
    record = _child(conn)
    event = {"session_id": "child", "tool_name": "Bash", "tool_input": {"command": "make"}}
    _hook(permission_request, event, monkeypatch)
    other = {"session_id": "child", "tool_name": "Read", "tool_input": {"file_path": "a"}}
    _hook(post_tool_use, other, monkeypatch)
    assert prompts.detail_of(conn, "child") == "Bash: make"
    _hook(post_tool_use, event, monkeypatch)
    assert prompts.detail_of(conn, "child") == ""
    assert prompts.report(conn, [record], lambda s, b: None, now=1e12) == 0


def test_a_session_the_host_does_not_own_is_not_reported(home):
    conn = store.connect()
    _child(conn)
    prompts.record(conn, "child", "Bash")
    assert prompts.report(conn, [], lambda s, b: None, now=1e12) == 0
