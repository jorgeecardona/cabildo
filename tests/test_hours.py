"""cabildo hours: blocks, stretches, days and totals from the prompts a person typed."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from typing import Any

import pytest

from cabildo import cli, hours
from cabildo import mcp_server as srv
from tests.conftest import make_session

UTC = dt.UTC
MIN = 60.0


def at(day: int, hour: int, minute: int = 0, month: int = 3) -> float:
    """A moment in UTC. 2026-03-02 is a Monday."""
    return dt.datetime(2026, month, day, hour, minute, tzinfo=UTC).timestamp()


def p(ts: float, project: str = "crm", sid: str = "s1") -> hours.Prompt:
    return hours.Prompt(ts, project, sid)


def test_a_gap_over_the_limit_starts_a_new_block_and_each_block_has_a_tail() -> None:
    found = hours.blocks([p(at(2, 9)), p(at(2, 9, 20)), p(at(2, 10, 0)), p(at(2, 10, 5))])
    assert [(b.prompts, b.length / MIN) for b in found] == [(2, 25.0), (2, 10.0)]


def test_the_time_between_prompts_goes_to_the_project_of_the_first() -> None:
    (block,) = hours.blocks([p(at(2, 9), "crm"), p(at(2, 9, 10), "tyko"), p(at(2, 9, 12), "crm")])
    assert dict(block.seconds) == {"crm": 10 * MIN + 5 * MIN, "tyko": 2 * MIN}
    assert sum(block.seconds.values()) == block.length


@pytest.mark.parametrize(
    ("hour", "date"),
    [(3, dt.date(2026, 3, 1)), (4, dt.date(2026, 3, 2)), (23, dt.date(2026, 3, 2))],
)
def test_work_before_four_belongs_to_the_evening_before(hour: int, date: dt.date) -> None:
    assert hours.day_of(at(2, hour, 59), UTC) == date


def test_the_longest_stretch_is_a_run_without_a_pause_of_ten_minutes() -> None:
    day = [p(at(2, 9)), p(at(2, 9, 8)), p(at(2, 9, 16)), p(at(2, 9, 40)), p(at(2, 9, 45))]
    length, began, ended = hours._stretch(day, 10 * MIN)
    assert (length / MIN, began, ended) == (16.0, at(2, 9), at(2, 9, 16))
    assert hours._stretch([], 10 * MIN) == (0.0, 0.0, 0.0)


def test_the_report_has_every_day_of_the_window_and_the_hours_of_the_prompts() -> None:
    prompts = [
        p(at(2, 9)),
        p(at(2, 9, 30)),
        p(at(4, 23, 30)),
        p(at(4, 23, 50)),
        p(at(5, 0, 20)),
        p(at(5, 0, 45)),
    ]
    report = hours.build(prompts, at(5, 12), 5, tz=UTC)
    assert [d.date.day for d in report.days] == [1, 2, 3, 4, 5]
    assert [len(d.blocks) for d in report.days] == [0, 1, 0, 1, 0]
    assert report.days[3].prompts == 4  # the prompts after midnight are still the 4th
    assert report.hours_of_day[9] == 2
    assert (report.hours_of_day[23], report.hours_of_day[0]) == (2, 2)
    assert report.days[3].last == at(5, 0, 50)


def test_a_stretch_that_is_going_on_is_reported_with_its_start() -> None:
    prompts = [p(at(2, 9)), p(at(2, 9, 5)), p(at(2, 9, 12))]
    going = hours.build(prompts, at(2, 9, 20), 3, tz=UTC)
    assert (going.now_started, going.now_stretch / MIN) == (at(2, 9), 20.0)
    assert hours.build(prompts, at(2, 10), 3, tz=UTC).now_stretch == 0.0


def test_totals_count_the_streak_late_work_and_the_weekday_average() -> None:
    prompts = [p(at(2, 9)), p(at(2, 21, 30)), p(at(3, 10)), p(at(4, 10))]
    report = hours.build(prompts, at(5, 8), 5, tz=UTC)  # the 5th has not begun
    sums = hours.totals(report, UTC)
    assert sums is not None
    assert (sums.days_worked, sums.days, sums.streak) == (3, 5, 3)
    assert sums.late_share == pytest.approx(5 / 20)
    assert sums.weekday_average["Mon"] == pytest.approx(10 * MIN)
    assert sums.longest_day.date == dt.date(2026, 3, 2)
    assert hours.totals(hours.build([], at(5, 8), 5, tz=UTC), UTC) is None


def test_the_text_names_the_days_and_the_late_finish() -> None:
    prompts = [p(at(2, 9)), p(at(2, 10)), p(at(3, 23, 30)), p(at(4, 0, 40), "tyko")]
    report = hours.build(prompts, at(4, 12), 3, tz=UTC)
    out = hours.text(report, UTC)
    assert "Mon 03-02   09:00  10:05" in out
    assert "Tue 03-03   23:30  00:45" in out
    assert "Latest finish: Tue 03-03 at 00:45" in out
    assert "Earliest start: Mon 03-02 at 09:00" in out
    assert (
        hours.text(hours.build([], at(4, 12), 3, tz=UTC), UTC)
        == "No prompt of yours in this window."
    )


def test_the_json_is_plain_data() -> None:
    report = hours.build([p(at(2, 9))], at(2, 12), 2, tz=UTC)
    data = json.loads(json.dumps(hours.as_json(report, UTC)))
    assert data["totals"]["days_worked"] == 1
    assert data["days"][1]["blocks"][0]["projects"] == {"crm": 5 * MIN}
    assert (
        json.loads(json.dumps(hours.as_json(hours.build([], at(2, 12), 2, tz=UTC), UTC)))["totals"]
        is None
    )


def test_one_day_in_detail() -> None:
    report = hours.build([p(at(2, 9)), p(at(2, 9, 10), "tyko"), p(at(2, 14))], at(2, 15), 2, tz=UTC)
    out = hours.day_detail(report, dt.date(2026, 3, 2), UTC)
    assert out.splitlines()[0] == "Mon 2026-03-02: 0.3 h in 2 blocks."
    assert "09:00 to 09:15" in out
    assert "No prompt" in hours.day_detail(report, dt.date(2026, 3, 1), UTC)


def add(conn: Any, session: str, ts: float, body: str, project: str = "crm") -> None:
    conn.execute(
        "INSERT INTO transcript_messages(session_id, uuid, ts, role, project_name, body) "
        "VALUES(?,?,?,?,?,?)",
        (session, f"u{ts}{body[:8]}", ts, "user", project, body),
    )
    conn.commit()


@pytest.mark.parametrize(
    "text",
    [
        "The cabildo-push plugin sent a message: 1 new message(s)",
        "This session is being continued from a previous conversation",
        "Loop check for compute-ml kernel",
        "<command-name>/clear</command-name>",
        "[Request interrupted by user]",
    ],
)
def test_a_prompt_a_program_sent_is_not_counted(conn: Any, text: str) -> None:
    add(conn, "s1", at(2, 9), text)
    assert hours.human_prompts(conn, 0) == []


def test_short_prompts_are_counted_even_when_they_repeat(conn: Any) -> None:
    for n in range(6):
        add(conn, "s1", at(2, 9, n), "go")
    assert len(hours.human_prompts(conn, 0)) == 6


def test_a_long_text_that_repeats_is_a_script_and_is_not_counted(conn: Any) -> None:
    script = "Documentation pass for tyko. Your job is to read the docs again."
    for n in range(3):
        add(conn, f"s{n}", at(2, 9, n), script)
    add(conn, "s9", at(2, 9, 30), "a prompt a person typed, that is longer than forty characters")
    assert [x.session_id for x in hours.human_prompts(conn, 0)] == ["s9"]


def test_prompts_of_a_session_an_agent_started_are_not_counted(conn: Any) -> None:
    make_session(conn, "child")
    conn.execute(
        "INSERT INTO spawns(tag, parent_session, role, task, session_id, created_at) "
        "VALUES('t','parent','r','task','child',1)"
    )
    add(conn, "child", at(2, 9), "do the thing now please, a task text typed by the parent")
    add(conn, "human", at(2, 9, 1), "something the person typed in their own session")
    assert [x.session_id for x in hours.human_prompts(conn, 0)] == ["human"]


def test_the_command_prints_a_message_and_valid_json_with_no_prompts(
    conn: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["hours", "--days", "3"]) == 0
    assert "No prompt of yours" in capsys.readouterr().out
    assert cli.main(["hours", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["totals"] is None
    assert cli.main(["hours", "--day", "yesterday"]) == 2


def test_the_tool_gives_the_same_text_and_one_day(
    conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(srv, "_me", lambda _conn: "me")
    assert srv.hours_tool() == "No prompt of yours in this window."
    add(conn, "s1", dt.datetime.now().timestamp(), "a prompt the person typed just now")
    assert "Hours at the computer" in srv.hours_tool(days=3)
    today = hours.day_of(dt.datetime.now().timestamp()).isoformat()
    assert "1 blocks" in srv.hours_tool(days=3, day=today)
    assert srv.hours_tool(day="today") == "day must be YYYY-MM-DD, not 'today'"
    assert "hours" in {t.name for t in asyncio.run(srv.mcp.list_tools())}
