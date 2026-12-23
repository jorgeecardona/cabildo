"""Change which laptops see a room. ``MODEL`` lists the changes that are allowed (MACHINE-1).

This module is the only writer of the ``scope`` of a room that exists, apart from the database
migration: a ``musil.machine.Machine`` runs the actions of ``MODEL`` and ``RoomRow`` writes the
result. ``proj:`` and ``ws:`` rooms take their scope from their name and are not in the model.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, replace

from musil import Action, Model
from musil.machine import Conflict, Machine, Refused

NONE = "none"
"""The scope of a room that has no row yet."""


@dataclass(frozen=True, slots=True)
class RoomState:
    """One room: its scope, and whether it holds posts written on this laptop."""

    scope: str = NONE
    own_posts: bool = False


def _to(name: str, sources: tuple[str, ...], target: str) -> Action[RoomState]:
    return Action(name, lambda s: s.scope in sources, lambda s: replace(s, scope=target))


MODEL: Model[RoomState] = Model(
    init=RoomState(),
    actions=[
        # A join or a first post creates the room.
        _to("create_local", (NONE,), "local"),
        _to("create_shared", (NONE,), "shared"),
        # The owner of the room, by join_topic or [chat] share_general.
        _to("share", ("local", "shared"), "shared"),
        _to("unshare", ("local", "shared"), "local"),
        # A post of a paired laptop arrives, so the room is shared there.
        Action(
            "peer_post",
            lambda s: s.scope in (NONE, "shared") or (s.scope == "local" and not s.own_posts),
            lambda s: replace(s, scope="shared"),
        ),
        # A post written on this laptop. No code applies this action through the model.
        Action(
            "local_post",
            lambda s: s.scope != NONE and not s.own_posts,
            lambda s: replace(s, own_posts=True),
        ),
    ],
    edge_invariants={
        "a peer does not share a room that holds posts of this laptop": (
            lambda before, name, after: (
                name != "peer_post"
                or not (before.scope == "local" and before.own_posts)
                or after.scope == "local"
            )
        ),
    },
)


class RoomRow:
    """The scope of one room, for one write. The caller commits."""

    def __init__(self, conn: sqlite3.Connection, topic: str, *, now: float) -> None:
        self._conn = conn
        self._topic = topic
        self._now = now

    def load(self) -> RoomState:
        """The scope of the room, and whether it holds posts written here."""
        row = self._conn.execute(
            "SELECT scope, EXISTS(SELECT 1 FROM messages WHERE topic=topics.name "
            "AND provenance='local') FROM topics WHERE name=?",
            (self._topic,),
        ).fetchone()
        return RoomState() if row is None else RoomState(str(row[0]), bool(row[1]))

    def compare_and_set(self, expected: RoomState, new: RoomState) -> bool:
        """Write the scope in one statement that checks the room is still as ``expected``."""
        if expected.scope == NONE:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO topics(name, created_at, scope) VALUES (?,?,?)",
                (self._topic, self._now, new.scope),
            )
        else:
            cur = self._conn.execute(
                "UPDATE topics SET scope=? WHERE name=? AND scope=? AND ? = "
                "EXISTS(SELECT 1 FROM messages WHERE topic=? AND provenance='local')",
                (new.scope, self._topic, expected.scope, expected.own_posts, self._topic),
            )
        return cur.rowcount == 1


def apply(conn: sqlite3.Connection, topic: str, action: str, *, now: float) -> bool:
    """Run one action of ``MODEL`` on a room. False, and nothing written, when it is not allowed.

    The caller commits.
    """
    machine = Machine(MODEL, RoomRow(conn, topic, now=now))
    while True:
        try:
            machine.apply(action)
        except Refused:
            return False
        except Conflict:
            continue  # the room changed between the read and the write
        return True
