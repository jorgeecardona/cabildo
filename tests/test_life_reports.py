"""Who is told when a session fails or gets stuck, and that it is told once (LIFE-3)."""

from __future__ import annotations

import time
from collections.abc import Iterator

import pytest

pytest.importorskip("musil")
from cabildo import life_reports, lifetime_store, store


@pytest.fixture
def conn(home) -> Iterator:
    conn = store.connect()
    yield conn
    conn.close()


def _messages(conn, to: str) -> list[str]:
    rows = conn.execute("SELECT body FROM messages WHERE to_session=?", (to,)).fetchall()
    return [r["body"] for r in rows]


def _report(conn, after: float = 0.0) -> int:
    return life_reports.report(conn, lambda _s, _b: None, now=time.time() + after)


def _state(conn, conversation: str):
    return lifetime_store.ConversationStore(conn, conversation).load()


@pytest.mark.parametrize(
    ("action", "words"),
    [("fail_start", "failed to start"), ("crash", "crashed"), ("lose", "was lost")],
)
def test_each_failure_is_told_once_to_the_operator(conn, action, words) -> None:
    lifetime_store.apply(conn, "c1", "start")
    if action == "crash":
        lifetime_store.apply(conn, "c1", "rest")
    lifetime_store.apply(conn, "c1", action)

    assert (_report(conn), _report(conn)) == (1, 0)
    (body,) = _messages(conn, store.HUMAN_SESSION)
    assert words in body


def test_a_failure_goes_to_the_running_creator(conn) -> None:
    lifetime_store.apply(conn, "boss", "start")
    lifetime_store.apply(conn, "boss", "rest")
    lifetime_store.put_agent(conn, "c1", "boss", keep=False, deleted=False)
    conn.commit()
    lifetime_store.apply(conn, "c1", "start")
    lifetime_store.apply(conn, "c1", "lose")

    _report(conn)

    assert len(_messages(conn, "boss")) == 1
    assert _messages(conn, store.HUMAN_SESSION) == []


def test_an_end_on_purpose_is_not_told(conn) -> None:
    lifetime_store.apply(conn, "c1", "start")
    lifetime_store.apply(conn, "c1", "end")

    assert _report(conn) == 0


@pytest.mark.parametrize(
    ("actions", "words", "after"),
    [
        (["start"], "has not started", 61),
        (["start", "prompt"], "gave no hook signal", 1801),
        (["start", "wait"], "for a person", 1801),
    ],
)
def test_a_quiet_session_is_marked_and_told_once_and_stays_up(conn, actions, words, after) -> None:
    for action in actions:
        lifetime_store.apply(conn, "c1", action)
    conn.execute("UPDATE life_sessions SET waits_since=?", (time.time(),))

    assert _report(conn, 1) == 0
    assert (_report(conn, after), _report(conn, after)) == (1, 0)
    assert _state(conn, "c1").stuck
    (body,) = _messages(conn, store.HUMAN_SESSION)
    assert words in body


def test_an_idle_session_is_left_alone(conn) -> None:
    lifetime_store.apply(conn, "c1", "start")
    lifetime_store.apply(conn, "c1", "rest")

    assert _report(conn, 100_000) == 0


def test_the_next_hook_takes_the_mark_off(conn) -> None:
    lifetime_store.apply(conn, "c1", "start")
    lifetime_store.apply(conn, "c1", "prompt")
    _report(conn, 1801)

    lifetime_store.turn(conn, "c1", "prompt")

    assert not _state(conn, "c1").stuck


def test_a_timeout_of_zero_turns_the_report_off(conn, monkeypatch) -> None:
    from cabildo import config

    monkeypatch.setattr(config, "lifetime", lambda *_a: config.Lifetime(stuck_working=0))
    lifetime_store.apply(conn, "c1", "start")
    lifetime_store.apply(conn, "c1", "prompt")

    assert _report(conn, 100_000) == 0


def test_a_resume_that_exits_at_once_twice_is_not_tried_a_third_time(conn, tmp_path) -> None:
    """The ``oss/lead`` loop: keep a role, resume, the process exits before any hook."""
    from musil.machine import Refused

    loop = "life3-loop-7f1c"  # no process on this machine resumes it

    project = tmp_path / "projects" / "p"
    project.mkdir(parents=True)
    (project / f"{loop}.jsonl").write_text("{}\n")
    lifetime_store.put_agent(conn, "boss", "", keep=False, deleted=False)
    lifetime_store.put_agent(conn, loop, "boss", keep=False, deleted=False)
    conn.commit()
    lifetime_store.apply(conn, "boss", "start")
    lifetime_store.apply(conn, "boss", "rest")

    for _ in range(2):
        lifetime_store.resume(conn, loop, keep=True, config_dir=str(tmp_path))
        lifetime_store.exited(conn, loop, 0)
        _report(conn)

    with pytest.raises(Refused):
        lifetime_store.resume(conn, loop, keep=True, config_dir=str(tmp_path))
    assert len(_messages(conn, "boss")) == 2
    (body,) = _messages(conn, store.HUMAN_SESSION)
    assert "does not resume it again" in body
