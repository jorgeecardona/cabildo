"""Take and release an advisory claim. ``MODEL`` lists the changes that are allowed (MACHINE-1).

``store.acquire_claim`` and ``store.release_claim`` are the callers: a ``musil.machine.Machine``
runs the actions of ``MODEL`` and ``ClaimRow`` writes the result. The model is what one session
sees of one resource.
"""

from __future__ import annotations

import sqlite3

from musil import Action, Model
from musil.machine import Conflict, Machine

FREE = "free"
"""No row, or another session's expired row."""
MINE = "mine"
"""The row names this session, expired or not."""
OTHER = "other"
"""Another session holds it and it has not expired."""


def _action(name: str, sources: tuple[str, ...], target: str) -> Action[str]:
    return Action(name, lambda s: s in sources, lambda _s: target)


MODEL: Model[str] = Model(
    init=FREE,
    actions=[
        _action("acquire", (FREE, MINE), MINE),
        _action("release", (MINE,), FREE),
        # The session ends: ``store.end_session`` and ``lifetime_store`` delete its claims.
        _action("holder_ends", (MINE,), FREE),
        # What other sessions and time do. No code applies these two.
        _action("other_acquires", (FREE,), OTHER),
        _action("other_ends", (OTHER,), FREE),
    ],
    edge_invariants={
        "a held claim is not taken": lambda before, name, _after: (
            before != OTHER or name != "acquire"
        ),
        "a claim leaves its holder only by a release or the end of its session": (
            lambda before, name, after: (
                before != MINE or after == MINE or name in ("release", "holder_ends")
            )
        ),
    },
)


class ClaimRow:
    """The claim of one resource as ``session`` sees it, for one write."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        resource: str,
        session: str,
        *,
        now: float,
        ttl_seconds: float = 0.0,
        handle: str | None = None,
        project: str | None = None,
        note: str | None = None,
    ) -> None:
        self._conn = conn
        self._resource = resource
        self._session = session
        self._now = now
        self._expires = now + ttl_seconds
        self._handle = handle
        self._project = project
        self._note = note

    def load(self) -> str:
        """``FREE``, ``MINE`` or ``OTHER``."""
        row = self._conn.execute(
            "SELECT holder_session, expires_at FROM claims WHERE resource=?", (self._resource,)
        ).fetchone()
        if row is None:
            return FREE
        if row[0] == self._session:
            return MINE
        return OTHER if row[1] > self._now else FREE

    def compare_and_set(self, expected: str, new: str) -> bool:
        """Write the claim, or delete it, in one statement that checks who holds it, and commit."""
        del expected  # the WHERE clause says what may be replaced
        if new == MINE:
            cur = self._conn.execute(
                "INSERT INTO claims(resource, holder_session, holder_handle, project, note, "
                "acquired_at, expires_at) VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(resource) DO UPDATE SET holder_session=excluded.holder_session, "
                "holder_handle=excluded.holder_handle, project=excluded.project, "
                "note=excluded.note, acquired_at=excluded.acquired_at, "
                "expires_at=excluded.expires_at "
                "WHERE claims.holder_session=excluded.holder_session OR claims.expires_at<=?",
                (
                    self._resource,
                    self._session,
                    self._handle,
                    self._project,
                    self._note,
                    self._now,
                    self._expires,
                    self._now,
                ),
            )
        else:
            cur = self._conn.execute(
                "DELETE FROM claims WHERE resource=? AND holder_session=?",
                (self._resource, self._session),
            )
        self._conn.commit()
        return cur.rowcount == 1


def apply(row: ClaimRow, action: str) -> None:
    """Run one action of ``MODEL`` on ``row``.

    Raises:
        musil.machine.Refused: who holds the claim does not allow the action.
    """
    machine = Machine(MODEL, row)
    while True:
        try:
            machine.apply(action)
        except Conflict:
            continue  # another session changed the row between the read and the write
        return
