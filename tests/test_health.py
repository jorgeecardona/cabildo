"""Health: presence from the desktop, protected time, reminders and agents while away."""

from __future__ import annotations

import datetime as dt
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from cabildo import cli, config, health, hours

UTC = dt.UTC


def at(day: int, hour: int, minute: int = 0) -> float:
    """A moment in UTC. 2026-03-07 is a Saturday."""
    return dt.datetime(2026, 3, day, hour, minute, tzinfo=UTC).timestamp()


def minutes(day: int, hour: int, minute: int, count: int) -> list[int]:
    first = int(at(day, hour, minute) // 60)
    return list(range(first, first + count))


class Desktop:
    """Answers the two gdbus calls."""

    def __init__(self, idle_ms: int = 10, locked: bool = False, rc: int = 0) -> None:
        self.idle_ms, self.locked, self.rc = idle_ms, locked, rc

    def __call__(self, argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        idle = "IdleMonitor" in " ".join(argv)
        out = f"(uint64 {self.idle_ms},)" if idle else f"({str(self.locked).lower()},)"
        return subprocess.CompletedProcess(argv, self.rc, out, "")


@pytest.mark.parametrize(
    ("desktop", "there"),
    [
        (Desktop(10), True),
        (Desktop(59_000), True),
        (Desktop(61_000), False),
        (Desktop(10, locked=True), False),
        (Desktop(rc=1), None),
    ],
)
def test_there_means_input_in_the_last_minute_and_an_unlocked_screen(
    desktop: Desktop, there: bool | None
) -> None:
    assert health.present_now(desktop) is there


def test_a_computer_without_gdbus_says_nothing() -> None:
    def missing(*_a: Any, **_kw: Any) -> Any:
        raise FileNotFoundError

    assert health.present_now(missing) is None


@pytest.mark.parametrize(
    ("text", "days", "start", "end"),
    [
        ("weekends 14:00-24:00", {5, 6}, 840, 1440),
        ("Mon,Wed 19:00 - 21:30", {0, 2}, 1140, 1290),
        ("weekdays 18:00-20:00", {0, 1, 2, 3, 4}, 1080, 1200),
        ("daily 00:00-06:00", set(range(7)), 0, 360),
    ],
)
def test_a_protected_window_is_days_and_a_time_range(
    text: str, days: set[int], start: int, end: int
) -> None:
    window = health.parse_window(text)
    assert window is not None
    assert (set(window.days), window.start, window.end) == (days, start, end)


@pytest.mark.parametrize(
    "text",
    ["evenings", "weekends 14:00", "funday 10:00-11:00", "sat 11:00-10:00", "sat 10:70-11:00",
     "sat 23:00-25:00"],
)  # fmt: skip
def test_a_window_that_cannot_be_read_is_none(text: str) -> None:
    assert health.parse_window(text) is None


def test_the_settings_are_off_unless_the_machine_wide_config_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "config.toml"
    monkeypatch.setattr(config, "_global_path", lambda: path)
    assert health.settings() == health.Settings()
    path.write_text('[health]\npresence = true\nprotected = ["sat 14:00-24:00", "never"]\n')
    got = health.settings()
    assert (got.presence, got.remind, len(got.windows), got.bad) == (True, False, 1, ("never",))


def test_a_tick_notes_the_minute_only_when_presence_is_on(conn: Any) -> None:
    health.tick(conn, at(7, 15), config_now=health.Settings(), runner=Desktop())
    assert conn.execute("SELECT count(*) FROM presence").fetchone()[0] == 0
    on = health.Settings(presence=True)
    health.tick(conn, at(7, 15), config_now=on, runner=Desktop(120_000))
    health.tick(conn, at(7, 15) + 5, config_now=on, runner=Desktop())  # same minute: there wins
    health.tick(conn, at(7, 16), config_now=on, runner=Desktop(rc=1))  # unknown: nothing
    rows = conn.execute("SELECT minute, present FROM presence").fetchall()
    assert [(r[0], r[1]) for r in rows] == [(int(at(7, 15) // 60), 1)]


def test_the_reminder_comes_once_per_window_and_day_and_only_when_there(conn: Any) -> None:
    window = health.parse_window("daily 00:00-24:00")
    assert window
    said: list[str] = []
    on = health.Settings(remind=True, windows=(window,))

    def tick(now: float, desktop: Desktop) -> None:
        health.tick(conn, now, config_now=on, runner=desktop, notify=lambda t, _b: said.append(t))

    tick(at(7, 15), Desktop(120_000))
    assert said == []
    tick(at(7, 15, 1), Desktop())
    tick(at(7, 15, 2), Desktop())
    assert said == ["Protected time"]
    tick(at(8, 15), Desktop())
    assert len(said) == 2
    assert conn.execute("SELECT count(*) FROM presence").fetchone()[0] == 0  # presence is off


def test_no_reminder_unless_it_is_turned_on(conn: Any) -> None:
    window = health.parse_window("daily 00:00-24:00")
    assert window
    said: list[str] = []
    on = health.Settings(presence=True, windows=(window,))
    health.tick(
        conn, at(7, 15), config_now=on, runner=Desktop(), notify=lambda t, _b: said.append(t)
    )
    assert said == []


def test_a_sitting_ends_after_five_minutes_away() -> None:
    there = minutes(7, 9, 0, 30) + minutes(7, 9, 34, 10) + minutes(7, 11, 0, 5)
    (day,) = health.sittings(there, UTC)
    assert (day.minutes, day.breaks, day.longest) == (45, 1, 44)
    assert day.longest_from == int(at(7, 9) // 60)


def test_protected_time_counts_the_work_inside_the_window() -> None:
    window = health.parse_window("weekends 14:00-24:00")
    assert window
    worked = set(minutes(7, 13, 50, 40) + minutes(8, 15, 0, 5) + minutes(9, 15, 0, 60))
    dates = [dt.date(2026, 3, d) for d in (7, 8, 9)]
    got = health.protected_days([window], worked, dates, at(9, 23), UTC)
    assert [(p.date.day, p.minutes, p.kept) for p in got] == [(7, 30, False), (8, 5, True)]
    assert health.protected_days([window], worked, dates, at(7, 12), UTC) == []  # not started


def test_agents_count_only_while_the_human_was_away(conn: Any) -> None:
    for n, (ts, sid) in enumerate(
        [(at(7, 10, 1), "a"), (at(7, 10, 2), "b"), (at(7, 10, 3), "a"), (at(7, 12), "a")]
    ):
        conn.execute(
            "INSERT INTO usage_messages(message_id, ts, session_id, project, model, input, "
            "output, cache_read, cache_write) VALUES(?,?,?,?,?,0,0,0,0)",
            (f"m{n}", ts, sid, "p", "model"),
        )
    conn.commit()
    got = health.agents_away(conn, 0, set(minutes(7, 12, 0, 1)))
    assert got == health.Away(clock=5, agents=10)


def test_the_report_text_has_the_three_sections(conn: Any) -> None:
    window = health.parse_window("weekends 14:00-24:00")
    assert window
    for m in minutes(7, 15, 0, 90):
        health.note(conn, m * 60, True)
    base = hours.build([hours.Prompt(at(7, 15), "crm", "s")], at(7, 18), 2, tz=UTC)
    current = health.Settings(presence=True, windows=(window,), bad=("never",))
    out = health.text(health.collect(conn, base, at(7, 18), current, UTC), UTC)
    assert "At the computer" in out
    assert "1.5 h from 15:00" in out
    assert "Protected time, weekends 14:00-24:00: kept 0 of 1 days, 1.5 h" in out
    assert "Cannot read [health] protected: never" in out


def test_nothing_configured_and_nothing_noted_gives_no_text(conn: Any) -> None:
    base = hours.build([], at(7, 18), 2, tz=UTC)
    assert health.text(health.collect(conn, base, at(7, 18), health.Settings(), UTC), UTC) == ""


def test_the_command_json_has_the_health_part(
    conn: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["hours", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["health"]["away"] == {"clock": 0, "agents": 0}
