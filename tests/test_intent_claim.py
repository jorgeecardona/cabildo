"""The claim of one intent runs the ``claim`` action of ``cabildo.intents`` against the DB."""

from __future__ import annotations

import time

import pytest
from musil.machine import Machine, Refused

from cabildo import intents, store

from .conftest import make_session


def _queue(conn, project: str = "alpha") -> int:
    make_session(conn, "s1", handle="worker")
    return store.request_intent(
        conn,
        from_session="s1",
        from_handle="worker",
        project=project,
        action="push",
        params={"cwd": "/nope", "target": "main"},
    )


def _claim_store(conn, intent_id: int, worker: str = "w2", max_gates: int = 2):
    return intents.ClaimStore(conn, intent_id, worker=worker, max_gates=max_gates, now=time.time())


def test_a_claim_of_a_busy_lane_is_refused(conn):
    _queue(conn)
    second = _queue(conn)
    assert store.take_next_intent(conn, "w1") is not None
    with pytest.raises(Refused):
        Machine(intents.MODEL, _claim_store(conn, second)).apply("claim")


def test_a_lane_that_filled_after_the_read_writes_nothing(conn):
    first, second = _queue(conn), _queue(conn)
    late = _claim_store(conn, second)
    before = late.load()
    assert before == intents.IntentState("pending")
    assert intents.claim(conn, first, worker="w1", max_gates=2, now=time.time())
    assert late.compare_and_set(before, intents.IntentState("running")) is False
    row = store.get_intent(conn, second)
    assert row is not None
    assert (row["status"], row["worker"], row["attempts"]) == ("pending", None, 0)


def test_the_gate_cap_stops_a_claim_in_another_lane(conn):
    _queue(conn)
    other = _queue(conn, project="beta")
    assert store.take_next_intent(conn, "w1", max_gates=1) is not None
    assert not intents.claim(conn, other, worker="w2", max_gates=1, now=time.time())


def test_an_ended_intent_is_not_ended_or_claimed_again(conn):
    iid = _queue(conn)
    assert store.finish_intent(conn, iid, status="rejected", result={"why": "no"})
    assert store.finish_intent(conn, iid, status="done", result={}) is False
    assert not intents.claim(conn, iid, worker="w", max_gates=2, now=time.time())
    row = store.get_intent(conn, iid)
    assert row is not None
    assert (row["status"], row["result"]) == ("rejected", {"why": "no"})
