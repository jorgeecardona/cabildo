"""Denials and hook failures are rows in metrics.db, counted by rule and by day."""

from __future__ import annotations

import io
import json
import sqlite3
import sys

import pytest

from cabildo import guard, metrics, store
from cabildo.hooks import cli as hook_cli
from cabildo.hooks import pre_tool_use
from tests.conftest import make_session

DAY = 86400.0


@pytest.fixture
def meter(home):
    c = metrics.connect()
    yield c
    c.close()


def _rows(meter) -> list[sqlite3.Row]:
    return meter.execute("SELECT * FROM events ORDER BY id").fetchall()


def _run_hook(monkeypatch, event: str, payload: dict) -> None:
    monkeypatch.setattr(sys, "argv", ["cabildo-hook", event])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    hook_cli.main()


def test_an_event_is_a_row_with_a_short_detail(meter):
    metrics.event(metrics.DENY, "force-push", session_id="s", project="alpha", detail="x" * 500)
    (row,) = _rows(meter)
    assert (row["kind"], row["name"], row["session_id"], row["project"]) == (
        "deny",
        "force-push",
        "s",
        "alpha",
    )
    assert len(row["detail"]) == 200


def test_an_event_that_cannot_be_written_does_not_raise(home, monkeypatch):
    def broken() -> None:
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(metrics, "connect", broken)
    metrics.event(metrics.DENY, "push")


def test_the_summary_counts_per_kind_and_name(meter):
    for _ in range(3):
        metrics.event(metrics.DENY, "push")
    metrics.event(metrics.DENY, "force-push")
    metrics.event(metrics.HOOK_ERROR, "stop")
    got = [(e["kind"], e["name"], e["n"]) for e in metrics.events_summary(meter, 0.0)]
    assert got == [("deny", "push", 3), ("deny", "force-push", 1), ("hook_error", "stop", 1)]


def test_events_by_day_counts_one_kind(meter):
    metrics.event(metrics.HOOK_ERROR, "stop")
    metrics.event(metrics.HOOK_ERROR, "stop")
    metrics.event(metrics.DENY, "push")
    (day,) = metrics.events_by_day(meter, metrics.HOOK_ERROR, 0.0).items()
    assert day[1] == 2


def test_prune_deletes_old_events_too(meter):
    now = 1_800_000_000.0
    for at in (now - 40 * DAY, now - DAY):
        meter.execute("INSERT INTO events(at, kind, name) VALUES (?, 'deny', 'push')", (at,))
    meter.commit()
    metrics.prune(meter, now)
    assert [r["at"] for r in _rows(meter)] == [now - DAY]


def test_the_guard_names_the_rule_that_denied(conn):
    make_session(conn, "a", project="/repo/alpha", project_name="alpha")
    found = guard.deny_decision(conn, "a", "Bash", {"command": "git push --force origin main"})
    assert found is not None
    assert found.rule == "force-push"
    assert found.reason == guard.deny_reason(conn, "a", "Bash", {"command": "git push --force"})


def test_a_command_that_passes_has_no_decision(conn):
    make_session(conn, "a", project="/repo/alpha", project_name="alpha")
    assert guard.deny_decision(conn, "a", "Bash", {"command": "ls"}) is None


def test_a_denied_tool_call_leaves_one_event(conn, meter, monkeypatch, capsys):
    make_session(conn, "a", project="/repo/alpha", project_name="alpha")
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps(
                {
                    "session_id": "a",
                    "tool_name": "Bash",
                    "tool_input": {"command": "git push --force origin main"},
                }
            )
        ),
    )
    pre_tool_use.main()
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "deny"
    (row,) = _rows(meter)
    assert (row["kind"], row["name"], row["session_id"], row["project"], row["detail"]) == (
        "deny",
        "force-push",
        "a",
        "alpha",
        "Bash",
    )
    assert "origin" not in row["detail"]


def test_a_failing_hook_leaves_an_event(meter, monkeypatch):
    def locked(*_a: object, **_k: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "connect", locked)
    _run_hook(monkeypatch, "stop", {"session_id": "s1"})
    (row,) = _rows(meter)
    assert (row["kind"], row["name"], row["session_id"]) == ("hook_error", "stop", "s1")
    assert "database is locked" in row["detail"]


def test_a_push_denied_because_the_hook_failed_is_a_fail_closed_event(meter, monkeypatch, capsys):
    def locked(*_a: object, **_k: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "connect", locked)
    _run_hook(
        monkeypatch,
        "pre_tool_use",
        {"session_id": "s1", "tool_name": "Bash", "tool_input": {"command": "git push"}},
    )
    assert "deny" in capsys.readouterr().out
    (row,) = _rows(meter)
    assert (row["kind"], row["name"]) == ("fail_closed", "pre_tool_use")


def test_standup_lists_denials_and_failures_of_the_window(conn, meter):
    from cabildo import standup

    metrics.event(metrics.DENY, "push")
    metrics.event(metrics.DENY, "push")
    metrics.event(metrics.HOOK_ERROR, "stop")
    data = standup.collect(conn, hours=1)
    assert data["events"] == {"deny:push": 2, "hook_error:stop": 1}
    assert "refused or failed: deny:push 2, hook_error:stop 1" in standup.render(data)


def test_cost_lists_denials_and_failures(meter, capsys, monkeypatch, tmp_path):
    from cabildo import cli, transcript

    monkeypatch.setattr(transcript, "transcript_root", lambda: tmp_path / "no-transcripts")
    metrics.event(metrics.DENY, "force-push", session_id="a")
    metrics.event(metrics.HOOK_ERROR, "stop", session_id="b")
    assert cli.main(["cost", "--days", "1"]) == 0
    out = capsys.readouterr().out
    assert "Guard denials and hook failures" in out
    assert "force-push" in out and "hook failures per day" in out


def test_push_step_times_are_read_from_finished_pushes(conn):
    result = json.dumps(
        {"steps": [{"step": "gate", "s": 12.5}, {"step": "push", "s": 1.0}, {"step": "old"}]}
    )
    for finished in (1_000.0, 50.0):
        conn.execute(
            "INSERT INTO intents(created_at, from_session, action, params, status, finished_at, "
            "result) VALUES (1, 'x', 'push', '{}', 'done', ?, ?)",
            (finished, result),
        )
    conn.commit()
    assert store.push_step_times(conn, 500.0) == {"gate": [12.5], "push": [1.0]}


def test_cost_shows_where_pushes_spend_their_time(conn, meter, capsys, monkeypatch, tmp_path):
    from cabildo import cli, transcript

    monkeypatch.setattr(transcript, "transcript_root", lambda: tmp_path / "no-transcripts")
    conn.execute(
        "INSERT INTO intents(created_at, from_session, action, params, status, finished_at, "
        "result) VALUES (1, 'x', 'push', '{}', 'done', strftime('%s','now'), ?)",
        (json.dumps({"steps": [{"step": "gate", "s": 30.0}]}),),
    )
    conn.commit()
    assert cli.main(["cost", "--days", "1"]) == 0
    out = capsys.readouterr().out
    assert "Push steps" in out and "gate" in out and "30.0" in out
