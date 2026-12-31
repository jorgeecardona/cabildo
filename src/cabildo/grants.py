"""Change the status of a grant. ``MODEL`` lists the changes that are allowed (GRANT-1).

This module is the only writer of ``grants.status``: a ``musil.machine.Machine`` runs the actions
of ``MODEL`` and ``GrantStore`` writes the result. Who may decide is checked by the caller.
"""

from __future__ import annotations

import sqlite3
from typing import NamedTuple

from musil import Action, Model
from musil.machine import Machine

from . import store

NONE = "none"
"""The status of a grant that has no row yet."""


def _action(name: str, sources: tuple[str, ...], target: str) -> Action[str]:
    return Action(name, lambda s: s in sources, lambda _s: target)


MODEL: Model[str] = Model(
    init=NONE,
    actions=[
        _action("request", (NONE, "denied", "revoked"), "requested"),
        _action("grant", ("requested",), "granted"),
        _action("deny", ("requested",), "denied"),
        _action("revoke", ("granted",), "revoked"),
        # gate_topic: the project that gates a topic keeps access to it.
        _action("admit", (NONE, "requested", "granted", "denied", "revoked"), "granted"),
    ],
    edge_invariants={
        "access starts only from a decision": lambda _before, name, after: (
            after != "granted" or name in ("grant", "admit")
        ),
        "access ends only by a revoke": lambda before, name, after: (
            before != "granted" or after == "granted" or name == "revoke"
        ),
    },
)


class GrantKey(NamedTuple):
    """The columns that name one grant row."""

    grantee: str
    resource_kind: str
    resource: str
    capability: str

    @classmethod
    def of(cls, grantee: str, resource_kind: str, resource: str, capability: str) -> GrantKey:
        """The key with the grantee and the resource written the way they are stored."""
        return cls(
            (grantee or "").strip().lower(),
            resource_kind,
            store._norm_grant_resource(resource_kind, resource),
            capability,
        )


_WHERE = "WHERE grantee=? AND resource_kind=? AND resource=? AND capability=?"


class GrantStore:
    """The status of one grant row, for one write.

    ``by``, ``requested_by`` and ``note`` are written in the same statement as the status. The
    model does not see them.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        key: GrantKey,
        *,
        by: str | None = None,
        requested_by: str | None = None,
        note: str | None = None,
    ) -> None:
        self._conn = conn
        self._key = key
        self._by = by
        self._requested_by = requested_by
        self._note = note

    def load(self) -> str:
        """The status of the row, or ``NONE``."""
        row = self._conn.execute(f"SELECT status FROM grants {_WHERE}", self._key).fetchone()
        return str(row["status"]) if row else NONE

    def compare_and_set(self, expected: str, new: str) -> bool:
        """Write ``new`` in one statement if the status is still ``expected``, and commit."""
        now = store._now()
        decided_at = None if new == "requested" else now
        if expected == NONE:
            cur = self._conn.execute(
                "INSERT INTO grants(grantee,resource_kind,resource,capability,status,"
                "requested_by,decided_by,note,created_at,decided_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                (*self._key, new, self._requested_by, self._by, self._note, now, decided_at),
            )
        else:
            cur = self._conn.execute(
                "UPDATE grants SET status=?, requested_by=COALESCE(?, requested_by), "
                f"decided_by=?, note=COALESCE(?, note), decided_at=? {_WHERE} AND status=?",
                (new, self._requested_by, self._by, self._note, decided_at, *self._key, expected),
            )
        self._conn.commit()
        return cur.rowcount == 1


def grant_id(conn: sqlite3.Connection, key: GrantKey) -> int:
    """The id of the row of ``key``. The row must exist."""
    return int(conn.execute(f"SELECT id FROM grants {_WHERE}", key).fetchone()["id"])


def apply(
    conn: sqlite3.Connection,
    key: GrantKey,
    action: str,
    *,
    by: str | None = None,
    requested_by: str | None = None,
    note: str | None = None,
) -> int:
    """Run one action of ``MODEL`` on the grant of ``key`` and return the id of its row.

    Raises:
        musil.machine.Refused: the current status does not allow the action.
        musil.machine.Conflict: another writer changed the status first.
    """
    row_store = GrantStore(conn, key, by=by, requested_by=requested_by, note=note)
    Machine(MODEL, row_store).apply(action)
    return grant_id(conn, key)


def decide(conn: sqlite3.Connection, gid: int, action: str, *, by: str | None) -> str:
    """Run ``grant``, ``deny`` or ``revoke`` on the grant ``gid`` and return its new status.

    Raises:
        KeyError: no grant has this id.
        musil.machine.Refused: the current status does not allow the action.
        musil.machine.Conflict: another writer changed the status first.
    """
    row = store.get_grant(conn, gid)
    if row is None:
        raise KeyError(gid)
    # The stored values as they are: an old row can hold a path as its resource (#52).
    key = GrantKey(row["grantee"], row["resource_kind"], row["resource"], row["capability"])
    return Machine(MODEL, GrantStore(conn, key, by=by)).apply(action)
