"""``goals``: what a role is working on now, set by a person, with a way to tell it is done.

The ``goal`` in ``[roles]`` is what a role is for and is never done. A goal here is one job for
one role of one project: the ``outcome`` and the ``done_when`` that a reader can check. It is
keyed by the role, not by the session, so it stays across ``/clear`` and ``restart``. A role
has one open goal at a time.

cabildo never runs ``done_when``. It is text for the person who set the goal and for the holder.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from typing import Literal

from . import config, store

GoalState = Literal["open", "blocked", "done", "dropped"]
PERSON = "person"  # ``set_by`` of a goal set from the command line


class GoalError(Exception):
    """A goal that cannot be set or changed; the message says why."""


@dataclass(frozen=True)
class Goal:
    """One row of the ``goals`` table."""

    id: int
    project: str  # lower-case project name
    role: str  # role key, ``researcher:onebit`` for a ``per`` role
    outcome: str
    done_when: str
    set_by: str  # a role key, or ``PERSON``
    set_at: float
    state: GoalState = "open"
    state_at: float = 0.0
    result: str = ""  # what the holder gives when it closes the goal
    budget_usd: float = 0.0  # 0: no limit; not used yet
    warned_at: float = 0.0  # not used yet

    @property
    def current(self) -> bool:
        """Whether the role still has this goal: open, or blocked and waiting for the setter."""
        return self.state in ("open", "blocked")


def _goal(row: sqlite3.Row) -> Goal:
    return Goal(**{k: row[k] for k in row.keys()})  # noqa: SIM118 - sqlite3.Row has no dict view


def _one_line(text: str, limit: int) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def current(conn: sqlite3.Connection, project: str, role: str) -> Goal | None:
    """The open or blocked goal of a role, or None."""
    row = conn.execute(
        "SELECT * FROM goals WHERE project=? AND role=? AND state IN ('open','blocked')",
        (store.role_key(project), store.role_key(role)),
    ).fetchone()
    return _goal(row) if row else None


def listing(conn: sqlite3.Connection, project: str = "", *, closed: int = 0) -> list[Goal]:
    """The current goals, newest first, then up to ``closed`` goals that ended."""
    where = "AND project=?" if project else ""
    args = (store.role_key(project),) if project else ()
    rows = conn.execute(
        f"SELECT * FROM goals WHERE state IN ('open','blocked') {where} ORDER BY set_at DESC",
        args,
    ).fetchall()
    if closed:
        rows += conn.execute(
            f"SELECT * FROM goals WHERE state IN ('done','dropped') {where} "
            "ORDER BY state_at DESC LIMIT ?",
            (*args, closed),
        ).fetchall()
    return [_goal(r) for r in rows]


def set_goal(
    conn: sqlite3.Connection,
    project: str,
    role: str,
    outcome: str,
    done_when: str,
    *,
    set_by: str = PERSON,
    cwd: str | None = None,
) -> Goal:
    """Give a role a goal. An open goal the role had is dropped.

    Raises:
        GoalError: when ``outcome`` or ``done_when`` is empty, or the role is not in ``[roles]``
            (a typo would leave a goal that nobody holds).
    """
    outcome = _one_line(outcome, config.GOAL_MAX)
    done_when = _one_line(done_when, config.GOAL_MAX)
    if not outcome:
        raise GoalError("a goal needs an outcome")
    if not done_when:
        raise GoalError("a goal needs `done_when`: a command, a test id or a fact to check")
    if config.resolve_role(role, cwd, project) is None:
        raise GoalError(f"role '{role}' is not in [roles] of {project}")
    now = time.time()
    key = (store.role_key(project), store.role_key(role))
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "UPDATE goals SET state='dropped', state_at=? "
            "WHERE project=? AND role=? AND state IN ('open','blocked')",
            (now, *key),
        )
        cur = conn.execute(
            "INSERT INTO goals(project, role, outcome, done_when, set_by, set_at, state_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (*key, outcome, done_when, set_by, now, now),
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    row = conn.execute("SELECT * FROM goals WHERE id=?", (cur.lastrowid,)).fetchone()
    return _goal(row)


def close(conn: sqlite3.Connection, goal_id: int, state: GoalState, result: str = "") -> bool:
    """End a goal as ``done`` or ``dropped``, or mark it ``blocked``. False when it is not current."""
    cur = conn.execute(
        "UPDATE goals SET state=?, state_at=?, result=? WHERE id=? AND state IN ('open','blocked')",
        (state, time.time(), _one_line(result, config.GOAL_MAX), goal_id),
    )
    conn.commit()
    return cur.rowcount > 0


def line(goal: Goal) -> str:
    """The sentence a session reads about its goal: handoff and first message."""
    if goal.state == "blocked":
        return (
            f"Your current goal #{goal.id} is blocked: {goal.outcome} "
            f"Wait for {goal.set_by}. Do not work on it."
        )
    return f"Your current goal #{goal.id}: {goal.outcome} Done when: {goal.done_when}"


def line_for(conn: sqlite3.Connection, project: str | None, role: str | None) -> str:
    """``line`` of the current goal of a role, or "" when it has none."""
    if not project or not role:
        return ""
    found = current(conn, project, role)
    return line(found) if found else ""
