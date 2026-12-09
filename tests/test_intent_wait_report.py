"""The daemon's report of an intent does not wake an agent that waits for it with ``intent_wait``."""

from __future__ import annotations

import asyncio

import pytest

from cabildo import cli, mcp_server, store

from .conftest import make_session

REPORT = "✅ intent #12 `push` → done\npushed abc1234 on main (gate: PASS)"


@pytest.fixture
def agent(conn, monkeypatch) -> str:
    make_session(conn, "P", handle="pat")
    monkeypatch.setattr(mcp_server, "_me", lambda _conn: "P")
    return "P"


def _report(conn, body: str = REPORT) -> dict:
    mid = store.post_message(
        conn, from_session="daemon", from_handle="daemon", body=body, to_session="P"
    )
    row = conn.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
    return dict(row)


def test_report_id_is_read_from_the_first_line() -> None:
    assert store.intent_report_id(REPORT) == 12
    assert store.intent_report_id("❌ intent #3 `push` → failed") == 3
    assert store.intent_report_id("⚠️ intent #40 `spawn` → done") == 40
    assert store.intent_report_id("please discuss intent #12 `push` later") is None
    assert store.intent_report_id("hello") is None


def test_a_report_wakes_when_nobody_waits_for_the_intent(conn, agent) -> None:
    m = _report(conn)
    assert cli._wakes(conn, agent, m) is True


def test_a_report_does_not_wake_while_intent_wait_runs(conn, agent) -> None:
    m = _report(conn)
    store.begin_intent_wait(conn, agent, 12, limit_s=60)
    assert cli._wakes(conn, agent, m) is False
    assert cli._wakes(conn, agent, _report(conn, "✅ intent #13 `push` → done")) is True


def test_a_wait_that_died_stops_covering_after_its_limit(conn, agent, monkeypatch) -> None:
    store.begin_intent_wait(conn, agent, 12, limit_s=60)
    later = store._now() + 61
    monkeypatch.setattr(store.time, "time", lambda: later)
    assert store.intent_wait_covers(conn, agent, 12) is False


def test_a_wait_that_timed_out_does_not_cover(conn, agent) -> None:
    store.begin_intent_wait(conn, agent, 12, limit_s=60)
    store.end_intent_wait(conn, agent, 12, done=False)
    assert cli._wakes(conn, agent, _report(conn)) is True


def test_intent_wait_marks_the_report_read_when_it_returns_the_outcome(conn, agent) -> None:
    with store.connect() as c:
        done = c.execute(
            "INSERT INTO intents(id, created_at, from_session, action, params, status, result) "
            "VALUES (12, 0, 'P', 'push', '{}', 'done', '{\"ok\": true, \"sha\": \"abc\"}')"
        )
        c.commit()
        assert done.rowcount == 1
    m = _report(conn)
    out = asyncio.run(mcp_server.intent_wait(12))
    assert out["done"] is True
    stored = store.get_message(conn, agent, m["id"])
    assert stored is not None and stored["read"]
    assert store.intent_wait_covers(conn, agent, 12) is True


def test_a_daemon_report_is_previewed_whole_for_the_wake_text(conn) -> None:
    long_report = REPORT + "\n" + "x" * 300
    daemon = {**_report(conn, long_report), "from_display": "@daemon", "read": 0}
    assert len(cli._pull_row(daemon, 200)["preview"]) == len(long_report)
    other = {**daemon, "from_session": "A"}
    assert len(cli._pull_row(other, 200)["preview"]) == 200
