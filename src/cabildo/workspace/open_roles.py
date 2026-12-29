"""Which roles the workspace opens by itself (``[roles.<name>] open = true``).

When the workspace starts, each role that sets ``open`` and has no live holder is resumed from
its last conversation, one at a time. A role whose holder runs in the session host (the daemon's
``keep`` starts it there) gets a pane that attaches to it, so the role is on screen at once. The workspace runs ``plan`` on a timer and opens the first
pick, so a start never opens everything at once on a machine that throttles for heat.

A conversation that a process already runs is skipped, so the daemon's ``keep`` and the
workspace do not both resume it.

A role with ``per`` is skipped: the workspace cannot know which values to open. A role with no
conversation to resume is reported, and nothing new is started.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path

from cabildo import cloud, config, in_use, procs, roles, store


@dataclass(frozen=True)
class Pick:
    """One role to open: the conversation to resume and the folder it ran in."""

    project: str
    role: str
    session_id: str  # "" when the role has no conversation to resume
    cwd: str = ""


def _roots() -> Mapping[str, str]:
    """The first existing folder of each project of the registry."""
    out: dict[str, str] = {}
    for project, entry in cloud.project_registry().items():
        root = next((r for r in entry.get("roots") or [] if Path(r).is_dir()), "")
        if root:
            out[project] = root
    return out


def wanted() -> bool:
    """Whether any project has a role that sets ``open``."""
    return any(
        spec.open and not spec.per
        for project, root in _roots().items()
        for spec in config.role_specs(root, project).values()
    )


def plan(
    conn: sqlite3.Connection,
    tried: Collection[tuple[str, str]],
    open_ids: Collection[str],
    hosted: Collection[str] = (),
) -> list[Pick]:
    """The roles that set ``open`` and are neither tried nor already open in a pane.

    ``tried`` holds the (project, role) pairs the workspace already handled. ``open_ids`` are the
    session ids that panes show. ``hosted`` are the Claude session ids that the session host runs:
    a held role whose holder is one of them is picked, to attach a pane to it.
    """
    picks: list[Pick] = []
    listed = in_use.pending_roles(conn)  # the workspace resumes those from the list
    for project, root in sorted(_roots().items()):
        for name, spec in config.role_specs(root, project).items():
            if not spec.open or spec.per or (project, name) in tried:
                continue
            if (root, name) in listed:
                continue
            holders = store.role_holders(conn, name, project)
            if holders:
                shown = next(
                    (
                        h
                        for h in holders
                        if h["session_id"] in hosted and h["session_id"] not in open_ids
                    ),
                    None,
                )
                if shown is not None:
                    picks.append(Pick(project, name, shown["session_id"], shown["cwd"] or root))
                continue
            last = roles._last(conn, name, store.role_key(project), set())
            if last is None:
                picks.append(Pick(project, name, ""))
                continue
            row = store.get_session(conn, last.id)
            if last.id in open_ids or procs.resumes(last.id):
                continue  # a pane shows it, or another process (the daemon's keep) runs it
            picks.append(Pick(project, name, last.id, (row["cwd"] if row else "") or root))
    return picks
