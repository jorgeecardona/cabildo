"""The daemon log: a level on the lines that need one, the intent id on an action's lines."""

from __future__ import annotations

import pytest

from cabildo import actions, daemon, joblog


@pytest.fixture(autouse=True)
def _nothing_printed_yet(monkeypatch):
    monkeypatch.setattr(daemon, "_repeats", joblog.Hourly())


def test_an_info_line_keeps_its_old_shape(capsys, monkeypatch):
    monkeypatch.delenv("JOURNAL_STREAM", raising=False)
    daemon._log("hello")
    out = capsys.readouterr().out
    assert out.endswith(" hello\n") and "INFO" not in out


def test_a_warning_says_its_level(capsys, monkeypatch):
    monkeypatch.delenv("JOURNAL_STREAM", raising=False)
    daemon._log("it broke", "warning")
    out = capsys.readouterr().out
    assert " WARNING it broke\n" in out and not out.startswith("<")


@pytest.mark.parametrize(("level", "prefix"), [("warning", "<4>"), ("error", "<3>"), ("info", "")])
def test_the_journal_gets_a_priority(capsys, monkeypatch, level, prefix):
    monkeypatch.setenv("JOURNAL_STREAM", "8:12345")
    daemon._log("x", level)
    out = capsys.readouterr().out
    assert out.startswith(prefix) and out[len(prefix)].isdigit()


def test_the_lines_of_an_action_carry_the_intent_id(conn, capsys, monkeypatch):
    monkeypatch.delenv("JOURNAL_STREAM", raising=False)

    def action(_params, ctx):
        ctx.log("  running gate")
        return {"ok": True}

    monkeypatch.setitem(actions.ACTIONS, "probe", action)
    conn.execute(
        "INSERT INTO intents(created_at, from_session, action, params, status, started_at) "
        "VALUES (strftime('%s','now') - 9, 'x', 'probe', '{}', 'running', strftime('%s','now') - 7)"
    )
    conn.commit()
    row = conn.execute("SELECT * FROM intents").fetchone()
    intent = {**dict(row), "params": {}, "from_handle": "ana"}
    daemon.handle(conn, intent, actions.Ctx(worker="w"))
    out = capsys.readouterr().out
    assert f"#{row['id']} running gate" in out
    assert f"■ #{row['id']} done in " in out


def test_a_failed_intent_is_logged_as_a_warning(conn, capsys, monkeypatch):
    monkeypatch.delenv("JOURNAL_STREAM", raising=False)
    monkeypatch.setitem(actions.ACTIONS, "probe", lambda _p, _c: {"ok": False, "reason": "no"})
    conn.execute(
        "INSERT INTO intents(created_at, from_session, action, params, status) "
        "VALUES (strftime('%s','now'), 'x', 'probe', '{}', 'running')"
    )
    conn.commit()
    row = conn.execute("SELECT * FROM intents").fetchone()
    daemon.handle(conn, {**dict(row), "params": {}, "from_handle": "ana"}, actions.Ctx(worker="w"))
    assert "WARNING ■ #" in capsys.readouterr().out
