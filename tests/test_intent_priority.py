"""Intent priority: ordering, aging, bump, and position."""

from __future__ import annotations

import pytest

from cabildo import store

from .conftest import make_session


def queue(conn, *, priority: int = 0, action: str = "push", project: str = "alpha") -> int:
    make_session(conn, "s1", handle="worker")
    return store.request_intent(
        conn,
        from_session="s1",
        from_handle="worker",
        project=project,
        action=action,
        params={"cwd": "/nope", "target": "main"},
        priority=priority,
        priority_by="s1" if priority != 0 else None,
    )


def take(conn) -> int | None:
    intent = store.take_next_intent(conn, "w")
    return None if intent is None else intent["id"]


def test_parse_priority_all_values():
    assert store.parse_priority("urgent") == store.Priority.URGENT
    assert store.parse_priority("high") == store.Priority.HIGH
    assert store.parse_priority("normal") == store.Priority.NORMAL
    assert store.parse_priority("low") == store.Priority.LOW
    with pytest.raises(ValueError):
        store.parse_priority("bad")


def test_higher_priority_runs_first(conn):
    normal = queue(conn, priority=0, project="p1")
    high = queue(conn, priority=1, project="p2")
    assert take(conn) == high
    assert take(conn) == normal


def test_urgent_runs_before_high(conn):
    high = queue(conn, priority=1, project="p1")
    urgent = queue(conn, priority=2, project="p2")
    assert take(conn) == urgent
    assert take(conn) == high


def test_same_priority_fifo(conn):
    a = queue(conn, priority=1)
    b = queue(conn, priority=1, project="beta")
    assert take(conn) == a
    assert take(conn) == b


def test_priority_stored_in_db(conn):
    iid = queue(conn, priority=2)
    rows = conn.execute("SELECT priority, priority_by FROM intents WHERE id = ?", (iid,)).fetchone()
    assert rows[0] == 2
    assert rows[1] == "s1"


def test_bump_pending_intent(conn):
    iid = queue(conn, priority=0)
    result = store.bump_intent_priority(conn, iid, priority=store.Priority.HIGH, by="bumper")
    assert result["id"] == iid
    assert result["priority"] == 1
    assert result["priority_by"] == "bumper"


def test_bump_running_intent_refused(conn):
    iid = queue(conn, priority=0)
    store.take_next_intent(conn, "w")
    with pytest.raises(ValueError, match="running"):
        store.bump_intent_priority(conn, iid, priority=store.Priority.HIGH, by="bumper")


def test_bump_done_intent_refused(conn):
    iid = queue(conn, priority=0)
    store.take_next_intent(conn, "w")
    store.finish_intent(conn, iid, status="done", result={})
    with pytest.raises(ValueError):
        store.bump_intent_priority(conn, iid, priority=store.Priority.HIGH, by="bumper")


def test_intent_position_ahead_count(conn):
    queue(conn, priority=0, project="alpha")
    b = queue(conn, priority=0, project="alpha")
    pos_b = store.intent_position(conn, b)
    assert pos_b is not None
    assert pos_b.ahead >= 1


def test_intent_position_none_for_unknown(conn):
    pos = store.intent_position(conn, 99999)
    assert pos is None


def test_intent_position_running_id(conn):
    a = queue(conn, priority=0, project="alpha")
    b = queue(conn, priority=0, project="alpha")
    store.take_next_intent(conn, "w")
    pos_b = store.intent_position(conn, b)
    assert pos_b is not None
    assert pos_b.running_id == a
