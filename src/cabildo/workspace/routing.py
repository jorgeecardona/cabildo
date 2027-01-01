"""How to open a conversation of the list: the workspace and ``cabildo panel`` both use it."""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Literal

from cabildo import host, host_client, lifetime_store, start_command, store
from cabildo.workspace import sessions
from cabildo.workspace.agents import AgentState
from cabildo.workspace.launch import Config
from cabildo.workspace.sessions import Row


@dataclass(frozen=True)
class Route:
    """How to open one conversation.

    ``attach``: Claude runs it as a background agent, ``command`` attaches to it.
    ``hosted``: the session host runs it (``host``). ``resume``: ``command`` starts Claude on it.
    """

    kind: Literal["attach", "hosted", "resume"]
    session_id: str  # the session the viewer shows
    command: tuple[str, ...]  # empty for ``hosted``
    cwd: str | None  # where Claude starts; None: where the caller runs
    host: host.Record | None = None


def _running(ids: Iterable[str]) -> list[int] | None:
    """The processes that run one of these sessions, as far as cabildo sees; None for none."""
    try:
        with contextlib.closing(store.connect()) as conn:
            found = [i for i in ids if lifetime_store.runs(conn, i)]
            if not found:
                return None
            return sorted({p for i in found for p in lifetime_store.processes(conn, i)})
    except (sqlite3.Error, OSError):
        return None


def route(
    row: Row,
    here: str,
    agent: AgentState | None,
    loaded: bool,
    hosted: Callable[[], Iterable[host.Record]],
    config: Config,
    claude: str,
) -> Route | None:
    """How to open ``row`` from the directory ``here``; None when its directory is gone.

    A continuation (made by ← in Claude) is a background session whose own transcript holds
    no messages, so ``--resume`` cannot load it: it is attached. So is it before the first
    ``claude agents`` answer (``loaded`` false), when ``agent`` says nothing yet. Conversations
    of ``here`` start there; another directory's start in their own.

    Raises:
        host_client.Refused: a process outside the session host runs the conversation, so a
            resume would be a second session of it (P-6).
    """
    s = row.resumable
    local = s.path.parent in sessions.project_dirs(here)
    cwd = None if local else sessions.launch_dir(s)
    attach = (agent is not None and agent.attachable) or (not loaded and len(row.chain) > 1)
    if attach:  # the agent runs on its own: any directory will do
        agent_id = agent.agent_id if agent else row.head.session_id[:8]
        return Route("attach", row.head.session_id, (claude, "attach", agent_id), cwd)
    if not local and cwd is None:
        return None
    owned = next((h for h in hosted() if h.claude_id in row.ids), None)
    if owned is None and (running := _running(row.ids)) is not None:
        owned = next((h for h in hosted() if h.pid in running), None)
        if owned is None:
            where = f" in process {', '.join(map(str, running))}" if running else ""
            msg = f"it already runs{where}. Go to that terminal."
            raise host_client.Refused(msg)
    if owned is not None:  # the session host already runs it: show that one
        return Route("hosted", s.session_id, (), cwd, owned)
    command = config.launch_for(row.meta.group).command(claude, "--resume", s.session_id)
    # the pane runs Claude itself, not the session host, so the mode is set here (ROLES-16)
    command = tuple(
        start_command.with_mode(
            command,
            role_mode=host_client.role_mode(None, cwd or here, command, s.session_id),
            cwd=cwd or here,
        )
    )
    return Route("resume", s.session_id, command, cwd)
