"""``route_replay``: score ``route`` against the prompts you typed.

For each prompt you typed (``hours.human_prompts``) of ``typed.GOAL_WORDS`` words or more, ask
``route`` where it would send that prompt, as you, using only the records older than the prompt.
Compare with the project you actually typed it in. Nothing is sent and no table is written, except
the search index (``know_docs``), which the search brings up to date: run it on a copy.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass

from . import hours, knows, router, typed

WRONG_SEND_LIMIT = 0.02  # auto-send stays off while more than this share is sent to a wrong project


@dataclass(frozen=True)
class Outcome:
    """What ``route`` did with one prompt."""

    project: str  # where you typed it
    chose: str  # the project of the route, "" when it asked
    action: str
    in_candidates: bool  # you typed it in a project the route listed
    names_project: bool  # the prompt contains a project name, which settles the route


@dataclass(frozen=True)
class Rates:
    """Shares of prompts by result. ``total`` is the number of prompts replayed."""

    total: int
    hit: float  # the route sent to the project you typed it in
    ask: float  # the route asked
    wrong: float  # the route sent to another project
    listed: float  # of the asks, the share where the right project was a candidate


def outcome(prompt: hours.Prompt, plan: router.Route, known: frozenset[str]) -> Outcome:
    """Compare one route with where the prompt was typed."""
    chose = plan.candidates[0].project if plan.action != "ask" and plan.candidates else ""
    return Outcome(
        project=prompt.project,
        chose=chose,
        action=plan.action,
        in_candidates=any(c.project == prompt.project for c in plan.candidates),
        names_project=bool(router.named(prompt.body, known)),
    )


def rates(outcomes: Sequence[Outcome]) -> Rates:
    """The shares of hit, ask and wrong send."""
    n = len(outcomes)
    if not n:
        return Rates(0, 0.0, 0.0, 0.0, 0.0)
    asks = [o for o in outcomes if not o.chose]
    return Rates(
        total=n,
        hit=sum(o.chose == o.project for o in outcomes) / n,
        ask=len(asks) / n,
        wrong=sum(bool(o.chose) and o.chose != o.project for o in outcomes) / n,
        listed=sum(o.in_candidates for o in asks) / len(asks) if asks else 0.0,
    )


def replay(
    conn: sqlite3.Connection, since: float, limit: int | None = None
) -> tuple[list[Outcome], list[Outcome]]:
    """Replay the goal-sized prompts typed since ``since``.

    Returns the outcomes of the prompts that name no project, and of those that do (the second
    group is easy: the name decides).
    """
    known = frozenset(
        r[0].lower()
        for r in conn.execute("SELECT DISTINCT project_name FROM sessions WHERE project_name <> ''")
    )
    prompts = [
        p for p in hours.human_prompts(conn, since) if len(p.body.split()) >= typed.GOAL_WORDS
    ]
    unnamed: list[Outcome] = []
    named: list[Outcome] = []
    for p in prompts[-limit:] if limit else prompts:
        try:
            plan = router.route(conn, p.body, home=None, visible=None, before=p.ts)
        except knows.KnowsError:
            continue
        o = outcome(p, plan, known)
        (named if o.names_project else unnamed).append(o)
    return unnamed, named
