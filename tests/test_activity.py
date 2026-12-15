"""activity.py: classify a session by what it is doing right now."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from cabildo.activity import Activity, measure, stoppable

HOUR = 3600.0
NOW = time.time()


def _status(tmp_path: Path, pid: int, session_id: str, status: str, ago_h: float = 7.0) -> None:
    folder = tmp_path / "sessions"
    folder.mkdir(exist_ok=True)
    (folder / f"{pid}.json").write_text(
        json.dumps(
            {
                "sessionId": session_id,
                "kind": "interactive",
                "status": status,
                "statusUpdatedAt": int((NOW - ago_h * HOUR) * 1000),
            }
        )
    )


@pytest.fixture(autouse=True)
def _patch_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("cabildo.activity.config_dir", lambda: tmp_path)


def _transcript(tmp_path: Path, sid: str) -> Path:
    p = tmp_path / f"{sid}.jsonl"
    p.write_text("")
    return p


def _make(
    pid: int = 100,
    sid: str = "s1",
    ids: tuple[str, ...] = ("s1",),
    transcript: Path | None = None,
    now: float = NOW,
    list_procs: Callable[[], list[tuple[int, int, str]] | None] = lambda: [],  # noqa: PIE807
    has_schedule=lambda _: False,
    has_role=lambda _: False,
    has_claim=lambda _: False,
    role_keeps=lambda _: (),
    tmp_path: Path | None = None,
) -> Activity:
    t = transcript or Path("/dev/null")
    return measure(
        sid,
        pid,
        ids,
        t,
        now=now,
        list_procs=list_procs,
        has_schedule=has_schedule,
        has_role=has_role,
        has_claim=has_claim,
        role_keeps=role_keeps,
    )


def test_missing_status_file_gives_unknown_keep(tmp_path: Path) -> None:
    a = _make(tmp_path=tmp_path)
    assert a.keeps == ("unknown",)
    assert a.state == "idle"


def test_busy_is_working(tmp_path: Path) -> None:
    _status(tmp_path, 100, "s1", "busy")
    a = _make(tmp_path=tmp_path)
    assert a.state == "working"
    assert a.keeps == ()


def test_waiting_is_waiting(tmp_path: Path) -> None:
    _status(tmp_path, 100, "s1", "waiting")
    a = _make(tmp_path=tmp_path)
    assert a.state == "waiting"
    assert a.keeps == ()


def test_idle_less_than_done_hours_is_idle(tmp_path: Path) -> None:
    _status(tmp_path, 100, "s1", "idle", ago_h=4.0)
    a = _make(tmp_path=tmp_path, now=NOW)
    assert a.state == "idle"
    assert a.keeps == ()


def test_idle_over_done_hours_is_done(tmp_path: Path) -> None:
    _status(tmp_path, 100, "s1", "idle", ago_h=9.0)
    a = _make(tmp_path=tmp_path, now=NOW)
    assert a.state == "done"
    assert a.keeps == ()


def test_role_keep_prevents_done(tmp_path: Path) -> None:
    _status(tmp_path, 100, "s1", "idle", ago_h=9.0)
    a = _make(
        tmp_path=tmp_path,
        now=NOW,
        has_role=lambda _: True,
        role_keeps=lambda _: ("role:lead",),
    )
    assert a.state == "idle"
    assert "role:lead" in a.keeps


def test_claim_keep_prevents_done(tmp_path: Path) -> None:
    _status(tmp_path, 100, "s1", "idle", ago_h=9.0)
    a = _make(tmp_path=tmp_path, now=NOW, has_claim=lambda _: True)
    assert a.state == "idle"
    assert "claim" in a.keeps


def test_schedule_keep_prevents_done(tmp_path: Path) -> None:
    _status(tmp_path, 100, "s1", "idle", ago_h=9.0)
    a = _make(tmp_path=tmp_path, now=NOW, has_schedule=lambda _: True)
    assert a.state == "idle"
    assert "schedule" in a.keeps


def test_shell_command_in_process_tree_is_working(tmp_path: Path) -> None:
    _status(tmp_path, 100, "s1", "idle", ago_h=4.0)
    shell = "/bin/bash -c source ~/.claude/shell-snapshots/snap.sh && make"
    procs = [(101, 100, "node"), (102, 101, shell)]
    a = _make(tmp_path=tmp_path, now=NOW, list_procs=lambda: procs)
    assert a.state == "working"


def test_shell_in_different_tree_is_not_working(tmp_path: Path) -> None:
    _status(tmp_path, 100, "s1", "idle", ago_h=4.0)
    shell = "/bin/bash -c source ~/.claude/shell-snapshots/snap.sh && make"
    procs = [(101, 999, "node"), (102, 101, shell)]  # 999 is a different root
    a = _make(tmp_path=tmp_path, now=NOW, list_procs=lambda: procs)
    assert a.state == "idle"


def test_subagent_written_recently_is_working(tmp_path: Path) -> None:
    _status(tmp_path, 100, "s1", "idle", ago_h=4.0)
    t = tmp_path / "s1.jsonl"
    t.write_text("")
    sub = t.with_suffix("") / "subagents" / "agent-1.jsonl"
    sub.parent.mkdir(parents=True)
    sub.write_text("{}\n")  # just written → within SUBAGENT_WINDOW
    a = measure("s1", 100, ("s1",), t, now=NOW, list_procs=lambda: [])  # noqa: PIE807
    assert a.state == "working"


def test_session_id_mismatch_gives_unknown_keep(tmp_path: Path) -> None:
    _status(tmp_path, 100, "other-session", "idle", ago_h=4.0)
    a = _make(tmp_path=tmp_path, now=NOW)
    assert a.keeps == ("unknown",)


def test_stoppable_returns_idle_and_done_with_no_keeps() -> None:
    base = Activity("s1", 100, "idle", NOW - 1 * HOUR, (), 0, 0)
    working = Activity("s2", 101, "working", NOW, (), 0, 0)
    waiting = Activity("s3", 102, "waiting", NOW, (), 0, 0)
    with_keep = Activity("s4", 103, "done", NOW - 10 * HOUR, ("role:lead",), 0, 0)
    done = Activity("s5", 104, "done", NOW - 10 * HOUR, (), 0, 0)

    result = stoppable([base, working, waiting, with_keep, done])
    assert {a.session_id for a in result} == {"s1", "s5"}
