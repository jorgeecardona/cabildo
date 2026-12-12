"""``route``: turn a goal into the next call that sets up the channel, as a person would.

A person with a goal picks a project, finds the agent that knows it, and either messages that
agent or starts a new one. This module makes the same choice from ``who_knows`` evidence. No model
runs. It changes nothing: the answer is a ``Route`` that names the tool call to make.

The decision, in order:

0. The goal names a tag (as a word) that exactly one active agent holds: ``send`` to that agent.
   You tag an agent to keep one idea in it, so the tag outranks the scores.
0. The goal names exactly one known project (as a word): that project is the best, whatever
   the scores.
1. No matching project, or the best score is under ``MIN_SCORE``: ``ask`` (the person decides).
2. The best two projects are within ``MARGIN`` of each other: ``ask``, with both as candidates.
3. The best project has an active agent that matched the goal: ``send`` to the best one.
4. The best project has a folder but no active agent: ``start`` a sibling there.
5. The best project has no known folder, or is not visible to the asker: ``ask``.

After that, a goal that names one role of the chosen project (as a word) goes to a live holder
of the role, or starts a sibling with the role, its ``model`` and its ``prompt`` from
``[roles]``. A start never goes past ``max``: a full role has a holder, so the goal goes to it.
"""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from . import config, knows, store
from .context import tree_root

MIN_SCORE = 30.0  # measured on a real bus: a stray word scores about 20, a project that knows 40+
MARGIN = 1.5  # the best project must score this many times the second one
BRIEF_MARK = knows.ROUTE_MARK  # how a routed message starts; ``who_knows`` does not index it

Action = Literal["send", "start", "ask"]


@dataclass(frozen=True)
class Candidate:
    """A project that matched the goal, with where to reach it."""

    project: str
    score: float
    reach: str  # "your project", "linked" or "request_access", as in ``knows.Match``
    cwd: str  # folder of its latest session, "" when none is known
    agent: knows.Agent | None  # its best active agent, None when none is active


@dataclass(frozen=True)
class Route:
    """The chosen next step for a goal. ``next_call`` is the tool call that does it."""

    action: Action
    goal: str
    reason: str
    candidates: tuple[Candidate, ...]
    next_call: Mapping[str, Any]

    def as_dict(self) -> dict[str, Any]:
        """The route as the MCP tool returns it."""
        return {
            "action": self.action,
            "goal": self.goal,
            "reason": self.reason,
            "next_call": dict(self.next_call),
            "candidates": [
                {
                    "project": c.project,
                    "score": round(c.score, 1),
                    "reach": c.reach,
                    "cwd": c.cwd,
                    "agent": c.agent.name or c.agent.session_id if c.agent else None,
                }
                for c in self.candidates
            ],
        }


def brief(goal: str, project: str = "") -> str:
    """The message the agent that receives the goal gets."""
    where = f" for the {project} project" if project else ""
    return f"{BRIEF_MARK} goal{where}:\n\n{goal}"


def _best_agent(match: knows.Match, tagged: Collection[str] = ()) -> knows.Agent | None:
    """The active agent that holds a tag named in the goal, else the one with most matches."""
    active = [a for a in match.agents if a.active]
    return max(active, key=lambda a: (a.session_id in tagged, a.matches), default=None)


def _ask(goal: str, reason: str, found: Sequence[Candidate]) -> Route:
    return Route("ask", goal, reason, tuple(found), {})


def named(goal: str, projects: Collection[str]) -> frozenset[str]:
    """The known projects whose name is a word of ``goal``."""
    said = set(re.findall(r"[a-z0-9][a-z0-9_-]*", goal.lower()))
    return frozenset(p for p in projects if p in said)


def holders(goal: str, tags: Mapping[str, frozenset[str]]) -> frozenset[str]:
    """The sessions that hold a tag which is a word of ``goal``. ``tags`` is by session id."""
    said = set(re.findall(r"[a-z0-9][a-z0-9_-]*", goal.lower()))
    return frozenset(sid for sid, held in tags.items() if held & said)


def decide(
    goal: str,
    matches: Sequence[knows.Match],
    cwds: Mapping[str, str],
    said: frozenset[str] = frozenset(),
    tagged: frozenset[str] = frozenset(),
) -> Route:
    """Pick the next step for ``goal`` from ranked ``matches``.

    Args:
        matches: ``knows.search`` output, best first.
        cwds: the folder of each project's latest session, by lower-case project name.
        said: the projects the goal names, from ``named``.
        tagged: the active sessions that hold a tag the goal names, from ``holders``.
    """
    found = tuple(
        Candidate(m.project, m.score, m.reach, cwds.get(m.project, ""), _best_agent(m, tagged))
        for m in matches
    )
    if len(tagged) == 1:
        (to,) = tagged
        why = f"{to} holds a tag named in the goal"
        call = {"tool": "send", "args": {"to": to, "body": brief(goal)}}
        return Route("send", goal, why, found, call)
    if len(said) == 1:
        (only,) = said
        pick = [c for c in found if c.project == only]
        top = pick[0] if pick else Candidate(only, 0.0, "linked", cwds.get(only, ""), None)
        found = (top, *(c for c in found if c.project != only))
    else:
        if not found or found[0].score < MIN_SCORE:
            return _ask(goal, "no project has records that match the goal", found)
        top = found[0]
        if len(found) > 1 and top.score < MARGIN * found[1].score:
            return _ask(goal, f"{top.project} and {found[1].project} match about equally", found)
    if top.reach == "request_access":
        return _ask(goal, f"{top.project} matched best but you must request_access first", found)
    text = brief(goal, top.project)
    if top.agent is not None:
        to = top.agent.session_id
        why = f"{top.project} matched best and {top.agent.name or to} is active there"
        return Route("send", goal, why, found, {"tool": "send", "args": {"to": to, "body": text}})
    if top.cwd:
        why = f"{top.project} matched best and no agent is active there"
        call = {"tool": "sibling_start", "args": {"cwd": top.cwd, "prompt": text}}
        return Route("start", goal, why, found, call)
    return _ask(goal, f"{top.project} matched best but no folder is known for it", found)


def words(goal: str) -> frozenset[str]:
    """The lower-case words of ``goal``."""
    return frozenset(re.findall(r"[a-z0-9][a-z0-9_-]*", goal.lower()))


PATH = re.compile(r"[\w.-]+(?:/[\w.-]+)+")


def path_tokens(goal: str) -> tuple[str, ...]:
    """The paths in ``goal``: words with a ``/`` in them, such as ``apps/api/main.py``."""
    return tuple(t.removeprefix("./") for t in PATH.findall(goal))


def role_by_path(specs: Mapping[str, config.Role], goal: str) -> str | None:
    """The one role whose ``paths`` hold a path of ``goal``, or None.

    A path is held when it is a role's folder or is below it (``apps/api`` holds
    ``apps/api/x.py``, not ``apps/api-gateway``). The longest folder wins. Two roles with the
    same longest folder give None.
    """
    best: dict[str, int] = {}
    for name, spec in specs.items():
        for folder in spec.paths:
            if any(t == folder or t.startswith(folder + "/") for t in path_tokens(goal)):
                best[name] = max(best.get(name, 0), len(folder))
    if not best:
        return None
    longest = max(best.values())
    winners = [n for n, size in best.items() if size == longest]
    return winners[0] if len(winners) == 1 else None


def with_role(conn: sqlite3.Connection, routed: Route, goal: str, me: str | None = None) -> Route:
    """``routed``, changed when the goal names one role of the chosen project.

    A live holder of the role (not ``me``) gets the goal. With no holder, a ``start`` carries the
    role, its ``model`` and its ``prompt``, and begins in the first folder of the role's ``paths``.
    A goal that names no role by word (the words of a path do not count) falls back to the role whose ``paths`` hold a path in it
    (``role_by_path``). An ``ask`` and a goal that names two roles stay as they are. A role only
    ``me`` holds stays as routed: ``me`` is the holder.
    """
    if routed.action == "ask" or not routed.candidates:
        return routed
    top = routed.candidates[0]
    specs = config.role_specs(top.cwd or None, top.project)
    spoken = words(re.sub(PATH, " ", goal))  # the words of a path are not role names
    named_roles = [n for n in specs if n in spoken]
    if len(named_roles) > 1:
        return routed
    name = named_roles[0] if named_roles else role_by_path(specs, goal)
    if name is None:
        return routed
    spec = specs[name]
    held = store.role_holders(conn, name, top.project)
    others = [h for h in held if h["session_id"] != me]
    text = brief(goal, top.project)
    if others:
        to = others[0]["session_id"]
        why = f"{store.display_name(others[0])} holds the role {name} in {top.project}"
        return Route(
            "send", goal, why, routed.candidates, {"tool": "send", "args": {"to": to, "body": text}}
        )
    if held or not top.cwd:
        return routed
    args: dict[str, Any] = {
        "cwd": spec.start_dir(tree_root(top.cwd)) or top.cwd,
        "prompt": "\n\n".join(p for p in (spec.prompt, text) if p),
        "role": name,
    }
    if spec.model:
        args["model"] = spec.model
    why = f"no live session holds the role {name} in {top.project}"
    return Route("start", goal, why, routed.candidates, {"tool": "sibling_start", "args": args})


def ancestors(paths: Mapping[str, str]) -> frozenset[str]:
    """The projects whose folder holds the folder of another project.

    A session started in ``~/projects`` makes a project named ``projects`` that is a folder of
    projects, not a project. ``paths`` is the main folder of each project, by project name.
    """
    return frozenset(
        name
        for name, path in paths.items()
        if any(other != name and p.startswith(path.rstrip("/") + "/") for other, p in paths.items())
    )


def umbrellas(conn: sqlite3.Connection) -> frozenset[str]:
    """The known projects that are only a folder of other projects, from ``ancestors``."""
    main: dict[str, str] = {}
    for r in conn.execute(
        "SELECT lower(project_name) AS name, project FROM sessions "
        "WHERE COALESCE(project_name,'') <> '' AND COALESCE(project,'') <> '' "
        "GROUP BY 1, 2 ORDER BY COUNT(*)"  # the folder with most sessions comes last, so it wins
    ):
        main[r["name"]] = r["project"]
    return ancestors(main)


def with_live(
    conn: sqlite3.Connection, match: knows.Match, me: str | None, now: float
) -> knows.Match:
    """``match`` with the active agents of its project added, so an agent with no matching record
    still gets the goal and no second agent starts. A project the asker may not read keeps none.
    """
    if match.reach == "request_access":
        return match
    have = {a.session_id for a in match.agents}
    extra = [
        knows.Agent(
            r["session_id"], store.display_name(r), r["role"] or "", True, r["last_seen_at"], 0
        )
        for r in conn.execute(
            "SELECT * FROM sessions WHERE status='active' AND lower(project_name)=? "
            "AND last_seen_at >= ? ORDER BY last_seen_at DESC",
            (match.project, now - store.ACTIVE_WINDOW),
        )
        if r["session_id"] != me and r["session_id"] not in have
    ]
    return replace(match, agents=(*match.agents, *extra))


def cwds(conn: sqlite3.Connection, projects: Sequence[str]) -> dict[str, str]:
    """The folder of the latest session of each project, by lower-case project name."""
    out: dict[str, str] = {}
    for p in projects:
        row = conn.execute(
            "SELECT cwd FROM sessions WHERE lower(project_name)=? AND COALESCE(cwd,'') <> '' "
            "ORDER BY last_seen_at DESC LIMIT 1",
            (p,),
        ).fetchone()
        if row:
            out[p] = row[0].split("/.claude/worktrees/")[0]  # the project, not an agent's worktree
    return out


def route(
    conn: sqlite3.Connection,
    goal: str,
    *,
    home: str | None,
    visible: set[str] | None,
    me: str | None = None,
    before: float | None = None,
) -> Route:
    """Route ``goal``: search the bus, then decide. ``before`` is for a replay: see ``knows.search``.

    Raises:
        knows.KnowsError: when the goal has no word to search.
    """
    known = {
        r[0].lower()
        for r in conn.execute("SELECT DISTINCT project_name FROM sessions WHERE project_name <> ''")
    }
    said = named(goal, known)
    active = [r[0] for r in conn.execute("SELECT session_id FROM sessions WHERE status='active'")]
    held = {sid: store.tags_of(conn, sid) for sid in active if sid != me}
    tagged = holders(goal, held)
    skip = umbrellas(conn) - said
    now = time.time()
    found = [
        m
        for m in knows.search(
            conn, goal, home=home, visible=visible, me=me, limit=15, before=before
        )
        if m.project not in skip
    ][:10]
    if len(said) == 1 and not any(m.project in said for m in found):
        (only,) = said  # a project the goal names but no record matched: still a project
        reach = "linked" if visible is None or only in visible else "request_access"
        found.insert(0, knows.Match(only, 0.0, reach, "", (), {}, (), ()))
    found = [with_live(conn, m, me, now) for m in found]
    routed = decide(goal, found, cwds(conn, [*{m.project for m in found}, *said]), said, tagged)
    return routed if len(tagged) == 1 else with_role(conn, routed, goal, me)
