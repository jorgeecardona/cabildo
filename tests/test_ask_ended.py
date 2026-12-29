"""A message to an ended session says so and can wake it (BUS-7)."""

from __future__ import annotations

from cabildo import cli, mcp_server, names, store


def _sessions(conn) -> str:
    """Register me and a session that has ended; return the ended one's robot name."""
    for sid in ("me", "gone-1234"):
        store.register_session(conn, sid, cwd="/x", project="/x", project_name="x")
    conn.execute("UPDATE sessions SET status='ended' WHERE session_id='gone-1234'")
    conn.commit()
    return names.robot_name("gone-1234")


def _wakes(conn) -> list[str]:
    return [i["params"]["session_id"] for i in store.list_intents(conn) if i["action"] == "wake"]


def test_an_agent_is_told_it_ended_and_nothing_is_sent(conn, capsys):
    name = _sessions(conn)

    assert cli.main(["send", "--session=me", f"--to={name}", "are you there?"]) == 1

    assert f"'{name}' ended" in capsys.readouterr().err
    assert store.inbox(conn, "gone-1234") == []


def test_wake_sends_the_message_and_asks_the_daemon_to_resume_it(conn, monkeypatch):
    name = _sessions(conn)
    monkeypatch.setattr(store, "session_has_process", lambda *_: False)

    assert cli.main(["send", "--session=me", f"--to={name}", "--wake", "q?"]) == 0

    assert [m["body"] for m in store.inbox(conn, "gone-1234")] == ["q?"]
    assert _wakes(conn) == ["gone-1234"]


def test_the_send_tool_says_the_same(conn, monkeypatch):
    name = _sessions(conn)
    monkeypatch.setattr(mcp_server, "_me", lambda _conn: "me")

    refused = mcp_server.send("q?", to=name)
    sent = mcp_server.send("q?", to=name, wake=True)

    assert "Wake it?" in refused["error"]
    assert sent["ok"]
    assert [m["body"] for m in store.inbox(conn, "gone-1234")] == ["q?"]


def test_a_name_nobody_had_is_still_unknown(conn, capsys):
    _sessions(conn)

    assert cli.main(["send", "--session=me", "--to=nobody-at-all", "q?"]) == 1

    assert "no agent matches" in capsys.readouterr().err
