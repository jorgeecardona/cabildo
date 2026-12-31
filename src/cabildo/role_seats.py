"""The seats of a role: who may take one, changed only through a model (LIFE-1).

A seat is held by a session, so an ended session holds none, and at most ``max`` conversations
hold a role at once. A person's tag is outside this: a person may tag a session past ``max``.

``model(limit)`` is checked in ``tests/models/test_model_role_seats.py``.
``musil.machine.Machine`` runs ``take`` and ``keep`` on the stored rows. This module imports
``musil`` at the top: import it inside a function (REL-13).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, replace

from musil import Action, Model
from musil.machine import Conflict, Machine, Refused

from . import config, lifetime_store, store


@dataclass(frozen=True, slots=True)
class Seat:
    """One role as one conversation sees it."""

    others: int = 0  # other conversations that hold the role
    mine: bool = False
    up: bool = True  # this conversation has not ended its session


def model(limit: int, crowd: int = 3) -> Model[Seat]:
    """The model of a role with ``max = limit`` (0 for no limit).

    ``crowd`` bounds the other holders that the check explores when there is no limit.
    """

    def free(s: Seat) -> bool:
        return limit == 0 or s.others + s.mine < limit

    return Model(
        init=Seat(),
        actions=[
            Action(
                "take",
                lambda s: s.up and not s.mine and (limit == 0 or s.others < limit),
                lambda s: replace(s, mine=True),
            ),
            Action("keep", lambda s: s.up and s.mine, lambda s: s),
            Action("release", lambda s: s.mine, lambda s: replace(s, mine=False)),
            Action("end", lambda s: s.up, lambda s: replace(s, up=False, mine=False)),
            Action("resume", lambda s: not s.up, lambda s: replace(s, up=True)),
            Action(
                "other_takes",
                lambda s: free(s) and s.others < max(limit, crowd),
                lambda s: replace(s, others=s.others + 1),
            ),
            Action(
                "other_leaves",
                lambda s: s.others > 0,
                lambda s: replace(s, others=s.others - 1),
            ),
        ],
        invariants={
            "at most max holders": lambda s: limit == 0 or s.others + s.mine <= limit,
            "an ended session holds no role": lambda s: s.up or not s.mine,
        },
    )


class SeatStore:
    """The ``musil.machine.Store`` of one role and one conversation."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        role: str,
        responsibilities: str | None,
        spec: config.Role | None,
    ) -> None:
        """Read and write the seat of ``role`` for ``session_id``."""
        self.conn = conn
        self.session_id = session_id
        self.role = role
        self.responsibilities = responsibilities
        self.spec = spec

    def load(self) -> Seat:
        """The current state."""
        row = store.get_session(self.conn, self.session_id)
        project = (row["project_name"] or "") if row else ""
        life = lifetime_store.latest(self.conn, self.session_id)
        if life is None:  # no hooks, so the bus row is all there is
            up, held = True, (row["role"] if row else "") or ""
        else:
            up = life["ended_at"] is None
            held = life["role"] if up else ""
        others = 0
        if self.spec is not None and self.spec.max and project:
            others = len(
                store.role_holders(
                    self.conn, self.role, project, [self.session_id], self.spec.group
                )
            )
        return Seat(others, store.role_key(held) == store.role_key(self.role), up)

    def compare_and_set(self, expected: Seat, new: Seat) -> bool:
        """Write the role if the state still equals ``expected``, in one transaction."""
        self.conn.commit()  # BEGIN fails inside a transaction
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self.load() != expected:
                self.conn.rollback()
                return False
            if new.mine:
                store.write_role(self.conn, self.session_id, self.role, self.responsibilities)
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise
        return True


def take(
    conn: sqlite3.Connection, session_id: str, role: str, responsibilities: str | None = None
) -> str | None:
    """Give a session a role. Returns why it was refused, or None when it has the role."""
    row = store.get_session(conn, session_id)
    cwd = row["cwd"] if row else None
    project = row["project_name"] if row else None
    spec = config.resolve_role(role, cwd, project)
    seats = SeatStore(conn, session_id, role, responsibilities, spec)
    machine = Machine(model(spec.max if spec else 0), seats)
    while True:
        seat = seats.load()
        if not seat.up:
            return "this session has ended, so it takes no role"
        try:
            machine.apply("keep" if seat.mine else "take")
        except Conflict:  # another session changed the seats between the read and the write
            continue
        except Refused:
            why = store.role_refusal(conn, role, cwd, project, [session_id])
            if why:
                return why
            continue  # a holder left just now
        return None
