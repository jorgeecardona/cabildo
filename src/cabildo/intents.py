"""Change the status of a queued intent. ``MODEL`` lists the changes that are allowed.

This module is the only writer of ``intents.status`` after a row is queued: a
``musil.machine.Machine`` runs the actions of ``MODEL`` and a store writes the result (D-4).

``MODEL`` is one row. It does not prove "one running intent per lane" over many rows:
``tests/models/test_model_intents_queue.py`` checks a lane with several intents.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, replace
from typing import Any

from musil import Action, Model
from musil.machine import Conflict, Machine, Refused

ENDED = ("done", "failed", "rejected", "expired", "dry_run", "unverified")

# Rows queued before the lane column existed fall back to a lane per project.
LANE = (
    "COALESCE({t}.lane, CASE WHEN {t}.action='push' "
    "THEN 'push:' || COALESCE({t}.project, '') ELSE '*' END)"
)

_LANE_BUSY = (
    "EXISTS(SELECT 1 FROM intents r WHERE r.status='running' "
    f"AND {LANE.format(t='r')} = {LANE.format(t='intents')})"
)
# A push is only claimed when fewer than ``max_gates`` pushes are running.
_GATES_FULL = (
    "(intents.action='push' AND "
    "(SELECT COUNT(*) FROM intents g WHERE g.status='running' AND g.action='push') >= ?)"
)


@dataclass(frozen=True, slots=True)
class IntentState:
    """One intent row. The two flags say why a pending row may not be claimed now."""

    status: str
    lane_busy: bool = False
    gates_full: bool = False


def _may_claim(s: IntentState) -> bool:
    return s.status == "pending" and not s.lane_busy and not s.gates_full


def _end(status: str) -> Action[IntentState]:
    return Action(
        f"end_{status}",
        lambda s: s.status in ("pending", "running"),
        lambda _s: IntentState(status),
    )


def _toggle(name: str, flag: str) -> Action[IntentState]:
    """Another row changes what this pending row sees. No code applies this action."""
    return Action(
        name,
        lambda s: s.status == "pending",
        lambda s: replace(s, **{flag: not getattr(s, flag)}),
    )


MODEL: Model[IntentState] = Model(
    init=IntentState("pending"),
    actions=[
        Action("claim", _may_claim, lambda _s: IntentState("running")),
        # A push whose daemon stopped runs again (REL-12).
        Action("requeue", lambda s: s.status == "running", lambda _s: IntentState("pending")),
        # The daemon that ran it died.
        Action("reap", lambda s: s.status == "running", lambda _s: IntentState("failed")),
        *[_end(status) for status in ENDED],
        _toggle("other_intent_in_lane", "lane_busy"),
        _toggle("other_push_gates", "gates_full"),
    ],
    terminal=lambda s: s.status in ENDED,
    edge_invariants={
        "claimed only from a free lane": lambda before, name, _after: (
            name != "claim" or not (before.lane_busy or before.gates_full)
        ),
        "an ended intent stays ended": lambda before, _name, after: (
            before.status not in ENDED or after == before
        ),
        "an intent starts to run only by a claim": lambda before, name, after: (
            after.status != "running" or before.status == "running" or name == "claim"
        ),
        "a running intent goes back to the queue only by a requeue": lambda before, name, after: (
            before.status != "running" or after.status != "pending" or name == "requeue"
        ),
    },
)


class ClaimStore:
    """A row and what blocks it, for the ``claim`` action."""

    def __init__(
        self, conn: sqlite3.Connection, intent_id: int, *, worker: str, max_gates: int, now: float
    ) -> None:
        self._conn = conn
        self._id = intent_id
        self._worker = worker
        self._max_gates = max_gates
        self._now = now

    def load(self) -> IntentState:
        """The row, with the two flags when it is pending."""
        row = self._conn.execute(
            f"SELECT status, {_LANE_BUSY}, {_GATES_FULL} FROM intents WHERE id=?",
            (self._max_gates, self._id),
        ).fetchone()
        if row is None:
            return IntentState("none")
        if row[0] != "pending":
            return IntentState(str(row[0]))
        return IntentState("pending", bool(row[1]), bool(row[2]))

    def compare_and_set(self, expected: IntentState, new: IntentState) -> bool:
        """Claim in one statement if the row is still pending and still free, and commit.

        ``expected`` is free in both flags: ``claim`` is enabled only then.
        """
        cur = self._conn.execute(
            "UPDATE intents SET status=?, worker=?, started_at=?, attempts=attempts+1 "
            f"WHERE id=? AND status=? AND NOT {_LANE_BUSY} AND NOT {_GATES_FULL}",
            (new.status, self._worker, self._now, self._id, expected.status, self._max_gates),
        )
        self._conn.commit()
        return cur.rowcount == 1


class EndStore:
    """The status of a row, for the actions that end it. ``result`` is written with it."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        intent_id: int,
        *,
        result: dict[str, Any] | None,
        now: float,
    ) -> None:
        self._conn = conn
        self._id = intent_id
        self._result = None if result is None else json.dumps(result)
        self._now = now

    def load(self) -> IntentState:
        """The status of the row."""
        row = self._conn.execute("SELECT status FROM intents WHERE id=?", (self._id,)).fetchone()
        return IntentState(str(row[0]) if row else "none")

    def compare_and_set(self, expected: IntentState, new: IntentState) -> bool:
        """Write the end in one statement if the status is still ``expected``, and commit."""
        cur = self._conn.execute(
            "UPDATE intents SET status=?, finished_at=?, result=COALESCE(?, result) "
            "WHERE id=? AND status=?",
            (new.status, self._now, self._result, self._id, expected.status),
        )
        self._conn.commit()
        return cur.rowcount == 1


class RequeueStore(EndStore):
    """A running row that goes back in the queue, marked with when it did."""

    def compare_and_set(self, expected: IntentState, new: IntentState) -> bool:
        cur = self._conn.execute(
            "UPDATE intents SET status=?, worker=NULL, started_at=NULL, "
            "params=json_set(params, '$._requeued', ?) WHERE id=? AND status=?",
            (new.status, self._now, self._id, expected.status),
        )
        self._conn.commit()
        return cur.rowcount == 1


def requeue(conn: sqlite3.Connection, intent_id: int, *, now: float) -> bool:
    """Put a running intent back in the queue. False when it is no longer running."""
    try:
        Machine(MODEL, RequeueStore(conn, intent_id, result=None, now=now)).apply("requeue")
    except (Refused, Conflict):
        return False
    return True


def claim(
    conn: sqlite3.Connection, intent_id: int, *, worker: str, max_gates: int, now: float
) -> bool:
    """Run ``claim`` on one row. False when it is no longer pending or no longer free."""
    row_store = ClaimStore(conn, intent_id, worker=worker, max_gates=max_gates, now=now)
    try:
        Machine(MODEL, row_store).apply("claim")
    except (Refused, Conflict):
        return False
    return True


def end(
    conn: sqlite3.Connection,
    intent_id: int,
    status: str,
    *,
    result: dict[str, Any] | None,
    now: float,
) -> bool:
    """End a pending or running intent. False, and nothing written, when it has ended."""
    machine = Machine(MODEL, EndStore(conn, intent_id, result=result, now=now))
    while True:
        try:
            machine.apply(f"end_{status}")
        except Refused:
            return False
        except Conflict:
            continue  # pending became running between the read and the write
        return True


def reap(conn: sqlite3.Connection, intent_id: int, *, result: dict[str, Any], now: float) -> bool:
    """Fail a running intent. False when it is no longer running."""
    try:
        Machine(MODEL, EndStore(conn, intent_id, result=result, now=now)).apply("reap")
    except (Refused, Conflict):
        return False
    return True
