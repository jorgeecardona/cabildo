"""Classify a Claude session by what it is doing right now.

This is used by the ``cabildo idle`` command and the daemon to decide which
sessions can be stopped.

The five states:

- ``working``: Claude Code reports ``busy``, or a shell command runs under its pid,
  or a subagent transcript was written in the last 2 minutes.
- ``waiting``: Claude Code reports ``waiting``.
- ``idle``: Claude Code reports ``idle`` and none of the above hold.
- ``done``: idle, and either idle 8 h or more with an empty ``keeps`` list.
- An unreadable status file is treated as ``idle`` with ``keeps=("unknown",)`` so
  it is never stopped.

``keeps`` is a tuple of reasons not to stop the session:

- ``"role:<name>"`` — holds a role.
- ``"claim"`` — holds an advisory claim.
- ``"schedule"`` — has a cron or wakeup in cabildo.
- ``"shell"`` — a shell command runs under its pid.
- ``"viewed"`` — the workspace saw it recently (set by callers, not here).
- ``"unknown"`` — the status file could not be read.

``stoppable`` returns the subset of activities with no keeps.

The rule that determines what can be stopped lives here (not in ``workspace/idle.py``);
``workspace/idle.py`` re-exports it for the workspace app.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from cabildo import crons, store
from cabildo.workspace.sessions import config_dir

# Claude Code marks every shell command with this substring in the command line.
SHELL_MARK = "/shell-snapshots/"

# How long a subagent transcript may be unwritten before it stops counting as
# "working".
SUBAGENT_WINDOW = 120.0  # seconds

# When idle for this many hours with no keeps, the session is "done".
DONE_HOURS = 8.0

State = Literal["working", "waiting", "idle", "done"]


@dataclass(frozen=True)
class Activity:
    """The current state of one Claude session."""

    session_id: str
    pid: int
    state: State
    since: float  # epoch seconds when the state began
    keeps: tuple[str, ...]  # reasons not to stop; empty means stoppable
    context_tokens: int  # prompt tokens of the last reply (what a wake re-reads)
    rss_mb: int  # resident memory of the Claude process, in MiB


# ---------------------------------------------------------------------------
# helpers that read external state


def _status_file(pid: int) -> dict | None:
    """The parsed Claude Code status file for ``pid``; None on any error."""
    try:
        path = config_dir() / "sessions" / f"{pid}.json"
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _subagent_mtime(transcript: Path) -> float:
    """The most recent mtime of any subagent transcript beside ``transcript``."""
    try:
        subagents = transcript.with_suffix("") / "subagents"
        return max((f.stat().st_mtime for f in subagents.rglob("*.jsonl")), default=0.0)
    except OSError:
        return 0.0


def _rss_mb(pid: int) -> int:
    """Resident memory of ``pid`` in MiB (from /proc; 0 on any error)."""
    try:
        page_kb = 4  # 4 KiB pages on x86 Linux; good enough
        return int(Path(f"/proc/{pid}/statm").read_text().split()[1]) * page_kb // 1024
    except (OSError, IndexError, ValueError):
        return 0


def _has_shell(pid: int, all_procs: Iterable[tuple[int, int, str]]) -> bool:
    """Whether a process tree rooted at ``pid`` has a shell-snapshot command."""
    under: dict[int, list[tuple[int, int, str]]] = {}
    for p in all_procs:
        under.setdefault(p[1], []).append(p)
    todo = list(under.get(pid, ()))
    while todo:
        p = todo.pop()
        if SHELL_MARK in p[2]:
            return True
        todo += under.get(p[0], ())
    return False


def _list_procs() -> list[tuple[int, int, str]] | None:
    """(pid, ppid, command) for every process; None when ps fails."""
    import subprocess

    try:
        r = subprocess.run(
            ["ps", "-A", "-ww", "-o", "pid=", "-o", "ppid=", "-o", "command="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
            stdin=subprocess.DEVNULL,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    out: list[tuple[int, int, str]] = []
    for line in r.stdout.splitlines():
        fields = line.split(None, 2)
        if len(fields) == 3:
            try:
                out.append((int(fields[0]), int(fields[1]), fields[2]))
            except ValueError:
                pass
    return out


def _holds_claim(session_ids: tuple[str, ...]) -> bool:
    """Whether any of ``session_ids`` holds an active advisory claim."""
    try:
        conn = store.connect()
        try:
            now = time.time()
            for sid in session_ids:
                row = conn.execute(
                    "SELECT 1 FROM claims WHERE holder_session=? AND expires_at>? LIMIT 1",
                    (sid, now),
                ).fetchone()
                if row:
                    return True
            return False
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return True  # unreadable: treat as keeping


def _holds_role(session_ids: tuple[str, ...]) -> bool:
    """Whether any of ``session_ids`` holds a role."""
    try:
        conn = store.connect()
        try:
            return any(store.held_roles(conn, sid) for sid in session_ids)
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return True


def _has_schedule(session_ids: tuple[str, ...]) -> bool:
    """Whether cabildo holds a cron or wakeup for any of ``session_ids``."""
    try:
        conn = store.connect()
        try:
            return any(crons.list_jobs(conn, sid) for sid in session_ids)
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return True


def _role_keeps(session_ids: tuple[str, ...]) -> tuple[str, ...]:
    """The role keeps for these session ids, e.g. ``("role:lead",)``."""
    try:
        conn = store.connect()
        try:
            roles: list[str] = []
            for sid in session_ids:
                for r in store.held_roles(conn, sid):
                    roles.append(f"role:{r}")
            return tuple(dict.fromkeys(roles))  # deduplicate, keep order
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return ("role:unknown",)


# ---------------------------------------------------------------------------
# public API


def measure(
    session_id: str,
    pid: int,
    ids: tuple[str, ...],
    transcript: Path,
    context_tokens: int = 0,
    *,
    now: float | None = None,
    list_procs: Callable[[], list[tuple[int, int, str]] | None] = _list_procs,
    has_schedule: Callable[[tuple[str, ...]], bool] = _has_schedule,
    has_role: Callable[[tuple[str, ...]], bool] = _holds_role,
    has_claim: Callable[[tuple[str, ...]], bool] = _holds_claim,
    role_keeps: Callable[[tuple[str, ...]], tuple[str, ...]] = _role_keeps,
) -> Activity:
    """Classify one Claude session and return its current activity.

    ``ids`` is every session id in the conversation chain (a ``continued-in``
    chain may span several ids).  ``transcript`` is the path of the most recent
    transcript file.
    """
    t = now or time.time()
    rss = _rss_mb(pid)
    data = _status_file(pid)

    if data is None:
        # Unreadable: treat as idle but never stoppable.
        return Activity(
            session_id=session_id,
            pid=pid,
            state="idle",
            since=t,
            keeps=("unknown",),
            context_tokens=context_tokens,
            rss_mb=rss,
        )

    # Check if the session id in the file matches what we expect.
    if data.get("sessionId") != session_id or data.get("kind") != "interactive":
        return Activity(
            session_id=session_id,
            pid=pid,
            state="idle",
            since=t,
            keeps=("unknown",),
            context_tokens=context_tokens,
            rss_mb=rss,
        )

    status = data.get("status", "")
    updated_at = float(data.get("statusUpdatedAt", 0)) / 1000

    if status == "waiting":
        return Activity(
            session_id=session_id,
            pid=pid,
            state="waiting",
            since=updated_at or t,
            keeps=(),
            context_tokens=context_tokens,
            rss_mb=rss,
        )

    # Check for subagent activity within the last SUBAGENT_WINDOW seconds.
    sub_mtime = _subagent_mtime(transcript)
    recently_active = sub_mtime >= t - SUBAGENT_WINDOW

    # Check for a shell command.
    shell = False
    if status == "busy" or recently_active:
        pass  # no need to check shell; we are already working
    else:
        procs = list_procs()
        if procs is not None:
            shell = _has_shell(pid, procs)

    if status == "busy" or recently_active or shell:
        return Activity(
            session_id=session_id,
            pid=pid,
            state="working",
            since=updated_at or t,
            keeps=(),
            context_tokens=context_tokens,
            rss_mb=rss,
        )

    # Idle: collect keeps.
    idle_since = max(updated_at, sub_mtime) if updated_at else t
    keeps: list[str] = []

    if has_role(ids):
        keeps += list(role_keeps(ids))
    if has_claim(ids):
        keeps.append("claim")
    if has_schedule(ids):
        keeps.append("schedule")

    idle_hours = (t - idle_since) / 3600.0
    state: State = "done" if not keeps and idle_hours >= DONE_HOURS else "idle"

    return Activity(
        session_id=session_id,
        pid=pid,
        state=state,
        since=idle_since,
        keeps=tuple(keeps),
        context_tokens=context_tokens,
        rss_mb=rss,
    )


def stoppable(activities: Iterable[Activity]) -> tuple[Activity, ...]:
    """The activities with no keeps (safe to stop).

    Never includes working or waiting sessions, or any with a non-empty
    ``keeps``.
    """
    return tuple(
        a
        for a in activities
        if a.state in ("idle", "done") and not a.keeps
    )
