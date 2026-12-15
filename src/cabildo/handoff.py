"""``handoff``: what a session that takes over a role needs to know about the one before it.

A session that replaces another (``/clear`` in the same Claude process) starts with an empty
conversation. This text gives it the role, its current goal, what you last typed in the old session, and the last thing
the old session said, so the work goes on without you typing the goal again. It is a summary: the
full transcript stays in ``transcript_messages``.
"""

from __future__ import annotations

import sqlite3

from . import config, goals, typed
from . import roles as _roles

GOAL_DAYS = 7  # how far back to look for your last goal
CLIP = 600  # characters kept of the goal and of the last message


def _clip(text: str) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= CLIP else flat[: CLIP - 1] + "…"


def last_said(conn: sqlite3.Connection, session_id: str) -> str:
    """The last message the session wrote, "" when it wrote none."""
    row = conn.execute(
        "SELECT body FROM transcript_messages WHERE session_id=? AND role='assistant' "
        "ORDER BY ts DESC LIMIT 1",
        (session_id,),
    ).fetchone()
    return row["body"] if row else ""


def text(
    conn: sqlite3.Connection,
    previous: sqlite3.Row,
    now: float,
    *,
    cause: str = "after /clear",
    note: str = "",
) -> str:
    """The handoff for the session that replaces ``previous``, which held a role.

    ``cause`` says why it was replaced. ``note`` is what the old session, or the one that
    restarted it, asks the new one to do first.
    """
    role = previous["role"]
    spec = config.resolve_role(role, previous["cwd"], previous["project_name"])
    purpose = spec.goal_text if spec is not None else ""
    goal = typed.goal_of(conn, previous["session_id"], now, GOAL_DAYS * 86400.0)
    said = last_said(conn, previous["session_id"])
    lines = [
        f"cabildo: you hold the role {role} again. This session replaced one that held it "
        f"({cause}), so you start with an empty conversation."
    ]
    if purpose:
        lines.append(f"The goal of this role: {purpose}")
    if spec is not None:
        ask = _roles.ask_block(spec)
        if ask:
            lines.append(ask)
    assigned = goals.line_for(conn, previous["project_name"], role)
    if assigned:
        lines.append(assigned)
    if goal:
        lines.append(f"The last thing you typed there: {_clip(goal)}")
    if said:
        lines.append(f"Its last message: {_clip(said)}")
    if note.strip():
        lines.append(f"Do this first: {_clip(note)}")
    if not purpose and not assigned and not goal and not said and not note.strip():
        lines.append("Nothing was recorded of what it was doing.")
    return "\n".join(lines)
