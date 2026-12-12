"""typed: the session you last wrote to, and your goal there."""

from __future__ import annotations

import time

from cabildo import store, typed
from tests.conftest import make_session

HOUR = 3600.0


def say(conn, sid: str, text: str, *, ago: float, uuid: str) -> None:
    conn.execute(
        "INSERT INTO transcript_messages(session_id, uuid, ts, role, project_name, body) "
        "VALUES(?,?,?,?,?,?)",
        (sid, uuid, time.time() - ago, "user", "tyko", text),
    )
    conn.commit()


def test_short_words_name_no_goal() -> None:
    assert typed.is_short("continue")
    assert typed.is_short("progress?")
    assert typed.is_short("go on")
    assert not typed.is_short("work the issue list")


def test_the_target_is_the_last_typed_session_with_its_latest_goal() -> None:
    conn = store.connect()
    make_session(conn, "a", project_name="tyko")
    make_session(conn, "b", project_name="crm")
    say(conn, "a", "add dataset versions to the registry", ago=3 * HOUR, uuid="1")
    say(conn, "a", "continue", ago=2 * HOUR, uuid="2")
    say(conn, "b", "go", ago=HOUR, uuid="3")
    say(conn, "b", "fix the invoice rounding bug today", ago=1.5 * HOUR, uuid="4")
    got = typed.last_target(conn, time.time())
    assert got is not None
    assert (got.session_id, got.goal) == ("b", "fix the invoice rounding bug today")


def test_a_loop_prompt_is_not_typed_by_you() -> None:
    conn = store.connect()
    make_session(conn, "a", project_name="tyko")
    make_session(conn, "b", project_name="crm")
    say(conn, "a", "add dataset versions to the registry", ago=2 * HOUR, uuid="1")
    say(conn, "b", "Loop tick (every 10 min): continue the work of the day", ago=HOUR, uuid="2")
    got = typed.last_target(conn, time.time())
    assert got is not None
    assert got.session_id == "a"


def test_an_ended_session_is_skipped_and_old_prompts_are_ignored() -> None:
    conn = store.connect()
    make_session(conn, "a", project_name="tyko")
    make_session(conn, "b", project_name="crm")
    say(conn, "a", "add dataset versions to the registry", ago=2 * HOUR, uuid="1")
    say(conn, "b", "fix the invoice rounding bug today", ago=HOUR, uuid="2")
    conn.execute("UPDATE sessions SET status='ended' WHERE session_id='b'")
    conn.commit()
    got = typed.last_target(conn, time.time())
    assert got is not None
    assert got.session_id == "a"
    assert typed.last_target(conn, time.time() + 9 * HOUR) is None
