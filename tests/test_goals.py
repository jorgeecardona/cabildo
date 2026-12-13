"""goals: a role has one current goal that a person sets and a session reads."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from cabildo import cli, config, goals, handoff, roles_keep, store
from tests.conftest import make_session


@pytest.fixture(autouse=True)
def roster(monkeypatch: pytest.MonkeyPatch) -> None:
    specs = {
        "pm": config.Role("pm", "Owns needs."),
        "researcher": config.Role("researcher", "Reads papers.", per="project"),
    }
    monkeypatch.setattr(config, "role_specs", lambda *_a, **_k: dict(specs))


def test_a_goal_has_an_outcome_and_a_way_to_check_it(conn: Any) -> None:
    got = goals.set_goal(conn, "Alpha", "PM", "Rank the needs", "prodc lint exits 0")
    assert (got.project, got.role, got.state) == ("alpha", "pm", "open")
    assert goals.current(conn, "alpha", "pm") == got
    assert got.set_by == goals.PERSON


@pytest.mark.parametrize(
    ("outcome", "done_when", "role", "why"),
    [
        ("", "x", "pm", "outcome"),
        ("x", "  ", "pm", "done_when"),
        ("x", "y", "pmm", "is not in"),
    ],
)
def test_a_goal_without_proof_or_for_an_unknown_role_is_refused(
    conn: Any, outcome: str, done_when: str, role: str, why: str
) -> None:
    with pytest.raises(goals.GoalError, match=why):
        goals.set_goal(conn, "alpha", role, outcome, done_when)
    assert goals.listing(conn) == []


def test_a_new_goal_drops_the_open_one(conn: Any) -> None:
    first = goals.set_goal(conn, "alpha", "pm", "one", "a")
    second = goals.set_goal(conn, "alpha", "pm", "two", "b")
    assert goals.current(conn, "alpha", "pm") == second
    old = goals.listing(conn, closed=5)[-1]
    assert (old.id, old.state) == (first.id, "dropped")


def test_a_role_with_per_has_a_goal_for_each_instance(conn: Any) -> None:
    goals.set_goal(conn, "alpha", "researcher:onebit", "read it", "notes exist")
    assert goals.current(conn, "alpha", "researcher:onebit") is not None
    assert goals.current(conn, "alpha", "researcher:other") is None


def test_close_ends_a_goal_once(conn: Any) -> None:
    got = goals.set_goal(conn, "alpha", "pm", "one", "a")
    assert goals.close(conn, got.id, "done", "test_x passes")
    assert not goals.close(conn, got.id, "dropped")
    assert goals.current(conn, "alpha", "pm") is None
    assert goals.listing(conn, closed=1)[0].result == "test_x passes"


def test_the_line_says_what_to_do_for_each_state(conn: Any) -> None:
    got = goals.set_goal(conn, "alpha", "pm", "Rank the needs", "prodc lint exits 0")
    assert "Done when: prodc lint exits 0" in goals.line(got)
    blocked = goals.Goal(**{**got.__dict__, "state": "blocked"})
    assert "Do not work on it" in goals.line(blocked)
    assert goals.line_for(conn, "alpha", "pm").startswith("Your current goal")
    assert goals.line_for(conn, "alpha", "") == ""


def test_the_handoff_gives_the_current_goal(conn: Any) -> None:
    make_session(conn, "old", project="/r/alpha", project_name="alpha")
    store.set_role(conn, "old", "pm", None)
    goals.set_goal(conn, "alpha", "pm", "Rank the needs", "prodc lint exits 0")
    previous = store.get_session(conn, "old")
    assert previous is not None
    text = handoff.text(conn, previous, time.time())
    assert "Your current goal #1: Rank the needs" in text
    assert "Nothing was recorded" not in text


def test_a_new_session_starts_with_the_current_goal() -> None:
    spec = config.Role("pm", goal="Keep needs sorted.", prompt="Start with inbox.")
    got = roles_keep.start_prompt(spec, "Your current goal #3: x Done when: y")
    assert got.index("Keep needs sorted") < got.index("goal #3") < got.index("Start with inbox")


def test_the_command_line_sets_lists_and_drops(
    conn: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".git").mkdir()
    base = ["goal", "--cwd", str(tmp_path)]
    assert cli.main([*base, "set", "pm", "Rank needs", "--done-when", "lint is green"]) == 0
    assert cli.main([*base, "set", "nobody", "x", "--done-when", "y"]) == 2
    assert cli.main([*base, "list"]) == 0
    out = capsys.readouterr().out
    assert "[open] Rank needs" in out
    assert "done when: lint is green" in out
    assert cli.main([*base, "drop", "pm", "--reason", "not now"]) == 0
    assert cli.main([*base, "drop", "pm"]) == 1
