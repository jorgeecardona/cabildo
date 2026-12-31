"""Each background job says in the log, once an hour, that it ran and what it saw (REL-15)."""

from __future__ import annotations

import time

import pytest

from cabildo import daemon, feeds, joblog, metrics, roles_keep, store

NOW = time.time()


def test_an_hourly_key_is_due_once_an_hour() -> None:
    hourly = joblog.Hourly()
    assert [hourly.due("a", t) for t in (0, 10, 3600)] == [True, False, True]
    assert hourly.due("b", 10)


def test_the_report_counts_the_queue_and_prints_each_hook_error_once(conn) -> None:
    lines: list[str] = []
    report = joblog.Report(lines.append, now=NOW - 10)
    store.request_intent(
        conn, from_session="A", from_handle=None, project=None, action="push", params={}
    )
    for _ in range(2):
        metrics.event(metrics.HOOK_ERROR, "stop", detail="OperationalError: database is locked")
    report.tick(time.time())
    report.tick(time.time() + 60)
    assert lines == [
        "queue: 1 pending (finished in the last hour, or waiting now)",
        "hooks: 2 error(s) since the last line",
        "hook error: stop: OperationalError: database is locked (2 time(s))",
    ]


def test_keep_says_once_an_hour_that_it_ran(conn) -> None:
    lines: list[str] = []
    keep = roles_keep.Supervisor(lines.append, load=lambda: 0.0, cores=4)
    keep.tick(NOW)
    keep.tick(NOW + 60)
    assert lines == [
        "roles keep: 0 project(s) with autostart read, 0 role(s) already run, "
        "0 start(s) in the last hour"
    ]


def test_feeds_say_once_an_hour_that_they_ran(monkeypatch: pytest.MonkeyPatch) -> None:
    lines: list[str] = []
    monkeypatch.setattr(feeds.config, "feeds", dict)
    supervisor = feeds.Supervisor(lines.append)
    supervisor.tick(NOW)
    supervisor.tick(NOW + 60)
    assert lines == ["feeds: 0 feed(s), 0 digest(s) sent since the last line"]


def test_the_daemon_prints_a_repeated_warning_once(capsys: pytest.CaptureFixture[str]) -> None:
    for _ in range(3):
        daemon._log("health: test repeat", "warning")
    daemon._log("plain line")
    daemon._log("plain line")
    out = capsys.readouterr().out
    assert out.count("health: test repeat") == 1
    assert out.count("plain line") == 2
