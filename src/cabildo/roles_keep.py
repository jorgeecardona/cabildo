"""``roles_keep``: start a session for each role that is short of its ``keep``.

A project opts in with ``[roles] autostart = true``. Each pass, for each role whose live holders
are fewer than ``keep``, the daemon continues the last conversation of the role (``claude
--resume``, so the conversation and its role come back) or, when the role has none, starts a
new session with the role's ``model`` and ``prompt``. The session asks a person to approve each
tool, as a sibling does: ``cabildo attach <id>`` answers it.

A conversation that a process already runs (``claude --resume <id>``) is not started again, so
the daemon and the workspace (``open = true``) do not both resume it.

Limits: one start per pass; nothing starts while the load average is over the number of cores;
a role starts at most ``STARTS_PER_HOUR`` times an hour, so a session that ends at once is not
started again forever.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from . import (
    cloud,
    config,
    goals,
    host,
    host_client,
    joblog,
    lifetime_store,
    procs,
    roles,
    store,
)
from .context import tree_root

CLAUDE = "claude"
STARTS_PER_HOUR = 3
ROLE_VAR = "CABILDO_ROLE"


@dataclass(frozen=True)
class Start:
    """One session to start for a role."""

    project: str
    cwd: str
    role: str
    resume: str  # Claude's session id of the conversation to continue, "" for a new one
    model: str = ""
    prompt: str = ""

    @property
    def command(self) -> list[str]:
        """The command that starts it."""
        out = [shutil.which(CLAUDE) or CLAUDE]
        if self.resume:
            out += ["--resume", self.resume]
        if self.model:
            out += ["--model", self.model]
        if self.prompt and not self.resume:
            out.append(self.prompt)
        return out


def _alive(pid: int) -> bool:
    """Whether a process with this id exists."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _ended(conn: sqlite3.Connection, session_id: str) -> bool:
    life = lifetime_store.latest(conn, session_id)
    return life is not None and life["ended_at"] is not None


def quiet_holders(
    conn: sqlite3.Connection, project: str, rows: tuple[roles.Row, ...]
) -> dict[str, int]:
    """For each role, the holders that are quiet but alive: not in ``Row.running``, whose Claude
    process still exists.

    ``Row.running`` counts only sessions seen in the last ``store.ACTIVE_WINDOW``. An agent that
    waits for you for hours is not in it, yet it holds the role, so it must not be replaced.
    """
    out: dict[str, int] = {}
    for row in rows:
        seen = {h.id for h in row.running}
        out[row.name] = sum(
            1
            for r in conn.execute(
                "SELECT session_id, claude_pid FROM sessions WHERE status='active' "
                "AND lower(trim(role))=? AND lower(trim(project_name))=?",
                (store.role_key(row.name), store.role_key(project)),
            )
            if r["session_id"] not in seen
            and _alive(r["claude_pid"] or 0)
            and not _ended(conn, r["session_id"])
        )
    return out


def has_conversation(session_id: str) -> bool:
    """Whether Claude has a transcript of the session. One with no turn has none, and
    ``claude --resume`` of it exits at once.
    """
    from .workspace.sessions import config_dir

    return any((config_dir() / "projects").glob(f"*/{session_id}.jsonl"))


def start_prompt(spec: config.Role, assigned: str = "") -> str:
    """The first message of a new session of a role: its goal, its current goal (``assigned``),
    who to ask, then its ``prompt``.
    """
    ask = roles.ask_block(spec)
    parts = [
        f"The goal of your role: {spec.goal_text}" if spec.goal_text else "",
        assigned,
        ask,
        spec.prompt,
    ]
    return "\n\n".join(p for p in parts if p.strip())


def plan(
    project: str,
    cwd: str,
    rows: tuple[roles.Row, ...],
    cwds: Mapping[str, str],
    quiet: Mapping[str, int] | None = None,
    assigned: Mapping[str, str] | None = None,
) -> list[Start]:
    """The sessions to start for the roles of one project that are short of ``keep``.

    ``cwds`` is the folder of each session id (to continue a conversation, Claude must start in
    the folder it ran in). ``quiet`` is the quiet but alive holders of each role, from
    ``quiet_holders``: they count against the gap.
    """
    out: list[Start] = []
    for row in rows:
        spec = config.role_specs(cwd, project).get(row.name)
        if row.gap - (quiet or {}).get(row.name, 0) <= 0 or spec is None:
            continue
        last = row.last
        resume = last.id if last is not None and cwds.get(last.id) else ""
        out.append(
            Start(
                project=project,
                cwd=cwds[resume] if resume else spec.start_dir(tree_root(cwd)) or cwd,
                role=row.name,
                resume=resume,
                model=spec.model,
                prompt=start_prompt(spec, (assigned or {}).get(row.name, "")),
            )
        )
    return out


def project_folders(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """The folders of each project, by lower-case name: the registry's ``roots`` first, then the
    folder where the project has most sessions.

    Only a main checkout counts (its ``.git`` is a folder). A git worktree is a copy of the repo
    for one piece of work, and it carries the repo's config: starting roles in each would start
    them once per worktree.
    """
    found: dict[str, list[str]] = {}
    for name, entry in cloud.project_registry().items():
        found[name.lower()] = [r for r in entry.get("roots") or [] if (Path(r) / ".git").is_dir()]
    seen: dict[str, str] = {}
    for r in conn.execute(
        "SELECT lower(project_name) AS name, project FROM sessions "
        "WHERE COALESCE(project_name,'') <> '' AND COALESCE(project,'') <> '' "
        "GROUP BY 1, 2 ORDER BY COUNT(*)"  # most sessions last, so it wins
    ):
        if (Path(r["project"]) / ".git").is_dir():
            seen[r["name"]] = r["project"]
    for name, folder in seen.items():
        if not found.get(name):
            found[name] = [folder]
    return {name: roots for name, roots in found.items() if roots}


def workspace_open() -> bool:
    """Whether a cabildo workspace is running on this machine, for any project."""
    from .workspace import focus

    return bool(focus.instances())


def short_roles(conn: sqlite3.Connection, project: str, roots: list[str]) -> list[tuple[str, int]]:
    """The roles of one project that are short of ``keep`` now, as ``(role, keep)``.

    A role is short when it has no live holder, no quiet but alive one, none about to restart, and
    no process runs its last conversation. Empty for a project that did not opt in.
    """
    cwd = next((r for r in roots if Path(r).is_dir()), "")
    if not cwd or not config.roles_autostart(cwd, project):
        return []
    rows = roles.report(conn, cwd, project)
    quiet = quiet_holders(conn, project, rows)
    for name in store.restarting(conn, project):
        quiet[name] = quiet.get(name, 0) + 1
    return [
        (row.name, row.keep)
        for row in rows
        if row.gap - quiet.get(row.name, 0) > 0
        and not (row.last is not None and procs.resumes(row.last.id))
    ]


class Supervisor:
    """The daemon's pass over the projects that opted in. ``tick`` never raises."""

    def __init__(
        self,
        log: Callable[[str], None],
        start: Callable[..., host.Record] = host_client.start_session,
        load: Callable[[], float] = lambda: os.getloadavg()[0],
        cores: int = os.cpu_count() or 1,
        workspace: Callable[[], bool] | None = None,
    ) -> None:
        self._log = log
        self._workspace = workspace  # None: start roles whether or not a workspace is open
        self._start = start
        self._load = load
        self._cores = cores
        self._starts: dict[tuple[str, str], list[float]] = {}
        self._running: set[tuple[str, str]] = set()  # roles whose conversation a process runs
        self._hourly = joblog.Hourly()
        self._autostart = 0  # projects with autostart that the last pass read
        self.error = ""  # what the last pass raised, "" when it ran clean (read by roles_watch)

    def tick(self, now: float | None = None) -> None:
        """Start at most one session for a role that is short of its ``keep``."""
        when = time.time() if now is None else now
        self.error = ""
        self._autostart = 0
        try:
            if self._workspace is not None and not self._workspace():
                self._report(when, "pass skipped: no workspace is open")
                return
            if self._load() > self._cores:
                self._report(when, "pass skipped: the load is over the number of cores")
                return
            conn = store.connect()
            try:
                for project, roots in sorted(project_folders(conn).items()):
                    if self._project(conn, project, roots, when):
                        break
                self._report(
                    when,
                    f"{self._autostart} project(s) with autostart read, "
                    f"{len(self._running)} role(s) already run, "
                    f"{sum(1 for ts in self._starts.values() for t in ts if when - t < 3600)} "
                    "start(s) in the last hour",
                )
            finally:
                conn.close()
        except Exception as exc:  # a bad project must not stop the daemon
            self.error = f"{type(exc).__name__}: {exc}"
            if self._hourly.due(self.error, when):
                self._log(f"roles keep: {self.error}")

    def _report(self, now: float, what: str) -> None:
        """Log what the last pass saw, at most once an hour."""
        if self._hourly.due("summary", now):
            self._log(f"roles keep: {what}")

    def _project(self, conn, project: str, roots: list[str], now: float) -> bool:
        cwd = next((r for r in roots if Path(r).is_dir()), "")
        if not cwd or not config.roles_autostart(cwd, project):
            return False
        self._autostart += 1
        rows = roles.report(conn, cwd, project)
        cwds = {
            r.last.id: (store.get_session(conn, r.last.id) or {"cwd": ""})["cwd"]
            for r in rows
            # With no folder, ``plan`` starts a new session in place of a resume that would exit.
            if r.last is not None
            and (has_conversation(r.last.id) or procs.resumes(r.last.id))
            # one that was ended on purpose is not continued: the role gets a new one
            and not lifetime_store.do_not_resume(conn, r.last.id)
        }
        quiet = quiet_holders(conn, project, rows)
        for name in store.restarting(conn, project):  # its new session is about to start
            quiet[name] = quiet.get(name, 0) + 1
        assigned = {r.name: goals.line_for(conn, project, r.name) for r in rows}
        for s in plan(project, cwd, rows, cwds, quiet, assigned):
            if s.resume and procs.resumes(s.resume):
                if (project, s.role) not in self._running:
                    self._log(f"roles keep: {project}/{s.role} already runs as {s.resume[:8]}")
                self._running.add((project, s.role))
                continue
            self._running.discard((project, s.role))
            key = (project, s.role)
            recent = [t for t in self._starts.get(key, []) if now - t < 3600]
            if len(recent) >= STARTS_PER_HOUR:
                if self._hourly.due(f"limit {project}/{s.role}", now):
                    self._log(
                        f"roles keep: {project}/{s.role} started {len(recent)} times in an hour; "
                        "no more starts until one is an hour old"
                    )
                continue
            self._starts[key] = [*recent, now]
            env = {**host_client.clean_env(), ROLE_VAR: s.role}
            how = f"continuing {s.resume[:8]}" if s.resume else "new"
            self._log(f"roles keep: starting {project}/{s.role} ({how}) in {s.cwd}")
            kwargs = {"keep": True} if s.resume else {}
            try:
                self._start(s.command, cwd=s.cwd, env=env, **kwargs)
            except host_client.Refused as exc:
                self._log(f"roles keep: {project}/{s.role} not started: {exc}")
                continue
            return True
        return False
