"""``cabildo restart-all``: restart every hosted idle session on the same conversation (LIFE-4).

After an upgrade each open Claude still runs the old MCP tools. Restarting a session starts its
MCP servers again. This module sorts the sessions of the session host into three lists:

- restart: idle now, so ending it loses no work.
- later: working, waiting at a prompt or starting. A later run, or ``--wait``, takes it.
- current: already on the installed build (its MCP server wrote that version, or it started after
  the install), so a restart would change nothing.
- cannot: no conversation id, no folder, no transcript, marked ``do_not_resume``, or not in the host.

A restart ends the process, marks the session ended on purpose (no report of a crash), and
resumes the same conversation in the host with the same role (P-6). cabildo decides every step
(P-7). The daemon is never touched: it is reloaded, not restarted.
"""

from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import __version__, host, host_client, in_use, lifetime_store, procs, store

EXIT_WAIT = 30.0  # seconds to wait for the old process to exit
POLL = 10.0  # seconds between two passes of ``--wait``
ROLE_VAR = "CABILDO_ROLE"


@dataclass(frozen=True)
class Item:
    """One hosted session and why it is in its list."""

    host_id: str
    conversation: str
    cwd: str
    role: str
    why: str = ""


@dataclass
class Plan:
    """The three lists."""

    restart: list[Item] = field(default_factory=list)
    later: list[Item] = field(default_factory=list)
    cannot: list[Item] = field(default_factory=list)
    current: list[Item] = field(default_factory=list)


@dataclass
class Result:
    """What a run did. ``failed`` sessions were ended and could not be started again."""

    restarted: list[Item] = field(default_factory=list)
    later: list[Item] = field(default_factory=list)
    cannot: list[Item] = field(default_factory=list)
    current: list[Item] = field(default_factory=list)
    failed: list[Item] = field(default_factory=list)


def ancestors(pid: int) -> set[int]:
    """The process ids above ``pid`` (its parent, that one's parent, up to init)."""
    found: set[int] = set()
    while pid > 1 and (stat := procs._stat(pid)) is not None:
        pid = stat[1]
        if pid in found:
            break
        found.add(pid)
    return found


def _states(conn: sqlite3.Connection) -> dict[str, str]:
    """The state of each open session, by conversation."""
    return {r["conversation"]: r["state"] for r in lifetime_store.open_sessions(conn)}


def _role(conn: sqlite3.Connection, conversation: str) -> str:
    """The role the conversation holds now, as ``CABILDO_ROLE`` would give it, else ""."""
    row = store.get_session(conn, conversation)
    return (row["role"] if row else "") or ""


def conversation_of(conn: sqlite3.Connection, record: host.Record) -> str:
    """The conversation a hosted session runs: the host's answer, else the active bus session
    whose Claude process is this record's process or runs below it.

    A session that no hook has reported has neither: it stays "" and cannot be restarted.
    """
    if record.claude_id:
        return record.claude_id
    for row in conn.execute(
        "SELECT session_id, claude_pid FROM sessions WHERE status='active' AND claude_pid>0 "
        "ORDER BY last_seen_at DESC"
    ):
        if row["claude_pid"] == record.pid or record.pid in ancestors(row["claude_pid"]):
            return row["session_id"]
    return ""


def current_check(
    conn: sqlite3.Connection,
    table: list[procs.Proc] | None = None,
    installed: float | None = None,
    version: str = __version__,
) -> Callable[[host.Record], bool]:
    """A test for "this session already runs the installed build", from one process table.

    A session is current when the cabildo MCP servers below its process all wrote the installed
    version. With no such server to read, it is current when its process started after the
    installed package was written.
    """
    table = procs.processes() if table is None else table
    installed = Path(__file__).stat().st_mtime if installed is None else installed

    def check(record: host.Record) -> bool:
        servers = [
            p
            for p in table
            if p.ppid == record.pid
            and any(os.path.basename(a) == "cabildo-mcp" for a in p.cmdline.split(" ")[:3])
        ]
        if servers:
            return all(
                store.mcp_server_version(conn, p.pid, procs.start_id(p.pid)) == version
                for p in servers
            )
        return record.started_at > installed

    return check


def plan(
    conn: sqlite3.Connection,
    records: Iterable[host.Record],
    *,
    own: set[int] | None = None,
    current: Callable[[host.Record], bool] | None = None,
) -> Plan:
    """Sort hosted sessions into restart, later and cannot.

    ``own`` are the process ids above this command: the session that runs it is left for later,
    because ending it would end the command.
    """
    out = Plan()
    states = _states(conn)
    is_current = current or current_check(conn)
    for record in records:
        conversation = conversation_of(conn, record)
        item = Item(record.id, conversation, record.cwd, _role(conn, conversation))

        def put(where: list[Item], why: str, item: Item = item) -> None:
            where.append(Item(item.host_id, item.conversation, item.cwd, item.role, why))

        if not conversation:
            put(out.cannot, "no conversation id yet")
        elif not os.path.isdir(record.cwd):
            put(out.cannot, f"its folder is gone: {record.cwd}")
        elif not lifetime_store.has_transcript(conversation):
            put(out.cannot, "no transcript to resume")
        elif lifetime_store.do_not_resume(conn, conversation):
            put(out.cannot, "marked do not resume")
        elif is_current(record):
            put(out.current, "already on the new build")
        elif record.pid in (own or set()):
            put(out.later, "it runs this command")
        elif (state := states.get(conversation, "")) == "idle":
            put(out.restart, "idle")
        elif state:
            put(out.later, {"waiting": "waiting at a prompt"}.get(state, state))
        else:
            put(out.later, "no sign of what it is doing")
    return out


def _restart_one(
    conn: sqlite3.Connection,
    item: Item,
    record: host.Record,
    *,
    start: Callable[..., object],
    alive: Callable[[int], bool],
) -> str:
    """Hang up ``record``, end its session on purpose, resume the conversation. "" on success."""
    host_client.kill_session(record.id)
    deadline = time.monotonic() + EXIT_WAIT
    while alive(record.pid) and time.monotonic() < deadline:
        time.sleep(0.5)
    if alive(record.pid):
        return "the process did not exit"
    lifetime_store.exited(conn, item.conversation, record.pid, clean=True)
    if not lifetime_store.processes(conn, item.conversation):
        store.end_session(conn, item.conversation)

    def with_role(command, **kwargs):
        env = {**(kwargs.pop("env", None) or {}), **({ROLE_VAR: item.role} if item.role else {})}
        return start(command, **kwargs, env=env, group=record.group, parent=record.parent)

    return in_use.start_resumed(item.conversation, item.cwd, start=with_role)


def run(
    conn: sqlite3.Connection,
    *,
    dry_run: bool = False,
    wait: float = 0.0,
    records: Callable[[], list[host.Record]] = host_client.list_sessions,
    start: Callable[..., object] = host_client.start_session,
    alive: Callable[[int], bool] = procs._alive,
    own: set[int] | None = None,
    current: Callable[[host.Record], bool] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Result:
    """Restart the idle sessions of the host. With ``wait`` seconds, try the busy ones again.

    ``dry_run`` only sorts. A session that changed since the plan is checked again just before
    it is ended: one that is no longer idle is left for later.
    """
    own = ancestors(os.getpid()) if own is None else own
    result = Result()
    done: set[str] = set()  # a session that was restarted is not restarted again by ``wait``
    end = time.monotonic() + wait
    while True:
        hosted = {r.id: r for r in records() if conversation_of(conn, r) not in done}
        sorted_ = plan(conn, hosted.values(), own=own, current=current)
        result.later, result.cannot = sorted_.later, sorted_.cannot
        result.current = sorted_.current
        if dry_run:
            result.restarted = sorted_.restart
            return result
        for item in sorted_.restart:
            if _states(conn).get(item.conversation) != "idle":
                result.later.append(replace(item, why="no longer idle"))
                continue
            why = _restart_one(conn, item, hosted[item.host_id], start=start, alive=alive)
            (result.failed if why else result.restarted).append(replace(item, why=why))
            done.add(item.conversation)
        if not result.later or time.monotonic() >= end:
            return result
        sleep(POLL)
