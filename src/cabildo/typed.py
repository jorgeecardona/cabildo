"""``typed``: the session you last wrote to, and what you asked of it.

A short word such as "continue" or "go" has no goal of its own: it means "the thing I asked you
a moment ago". This module finds that session and that goal from the prompts you typed (the same
filter as ``cabildo hours``: loops, plugins and agents are left out). It reads the transcripts the
bus already records and keeps no table of its own.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from . import hours, store

MAX_AGE = 8 * 3600.0  # a session you wrote to longer ago is not "the one I mean"
GOAL_WORDS = 5  # a typed prompt of this many words or more states a goal
SHORT_WORDS = 3  # a prompt of fewer words than this names no goal and no project


@dataclass(frozen=True)
class Target:
    """The session you last wrote to."""

    session_id: str
    project: str
    at: float  # when you last typed into it
    goal: str  # your latest goal-sized prompt in it, "" when it has none


def is_short(text: str) -> bool:
    """True when ``text`` is too short to name a goal: "continue", "go", "progress?"."""
    return len(text.split()) < SHORT_WORDS


def goal_of(conn: sqlite3.Connection, session_id: str, now: float, max_age: float = MAX_AGE) -> str:
    """Your latest goal-sized prompt typed into ``session_id`` within ``max_age``, "" when none."""
    typed = hours.human_prompts(conn, now - max_age)
    return next(
        (
            p.body
            for p in reversed(typed)
            if p.session_id == session_id and len(p.body.split()) >= GOAL_WORDS
        ),
        "",
    )


def last_target(conn: sqlite3.Connection, now: float, max_age: float = MAX_AGE) -> Target | None:
    """The session you last typed into that is still active and was written to within ``max_age``.

    Returns None when you typed nothing in that time, or the session has ended. A session that
    ended is not a target: the goal would go to nobody.
    """
    typed = hours.human_prompts(conn, now - max_age)
    for last in reversed(typed):
        row = store.get_session(conn, last.session_id)
        if row is None or row["status"] != "active":
            continue
        goal = next(
            (
                p.body
                for p in reversed(typed)
                if p.session_id == last.session_id and len(p.body.split()) >= GOAL_WORDS
            ),
            "",
        )
        return Target(last.session_id, last.project, last.ts, goal)
    return None
