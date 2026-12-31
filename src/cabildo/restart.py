"""``restart``: end a hosted session and start a new one with the same role and a handoff.

A session restarts itself when its context is full, or a role restarts another session of its
project. The role must allow it: ``restart = ["self"]`` for its own session, role names or
``"*"`` for others (``config.Role.may_restart``). Only a session the cabildo host owns can be
restarted, because the host is what closes and opens the terminal.

``ask`` checks the rules, writes a row in the ``restarts`` table and starts a detached worker
(``python -m cabildo.restart <id>``). The worker outlives the session it ends: it closes the old
session, waits for its process to exit, frees the role, and starts a new session in the same
folder with ``CABILDO_ROLE`` set. The new session is a fresh conversation. Its first message is
the handoff: your last goal in the old session, the last thing it said, and the note.

Limits: a role restarts at most ``RESTARTS_PER_HOUR`` times an hour, so a session that asks to
restart at once is not started forever.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass

from . import config, handoff, host, host_client, store

CLAUDE = "claude"
ROLE_VAR = "CABILDO_ROLE"
RESTARTS_PER_HOUR = 3
GRACE = 2.0  # seconds the worker waits, so the call that asked can return first
EXIT_WAIT = 30.0  # seconds the worker waits for the old Claude process to exit


class Refused(Exception):
    """The restart is not allowed or cannot be done. The message says why."""


@dataclass(frozen=True)
class Asked:
    """A restart that was accepted: the old session, its role and the row in ``restarts``."""

    restart_id: int
    session_id: str
    role: str
    itself: bool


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


def hosted(session: sqlite3.Row) -> host.Record | None:
    """The host's record of a session, found by its Claude process, or None when not hosted."""
    pid = session["claude_pid"] or 0
    for rec in host_client.list_sessions():
        if (pid > 0 and rec.pid == pid) or rec.session_id == session["session_id"]:
            return rec
    return None


def find(conn: sqlite3.Connection, caller: sqlite3.Row, target: str) -> sqlite3.Row:
    """The live session of the caller's project that ``target`` names.

    ``target`` is a session id (or its start), a handle, or a role held by exactly one session.

    Raises:
        Refused: when nothing, or more than one session, matches.
    """
    project = store.role_key(caller["project_name"] or "")
    key = target.strip().lstrip("@")
    live = [
        r for r in store.active_sessions(conn) if store.role_key(r["project_name"] or "") == project
    ]
    named = [
        r
        for r in live
        if r["session_id"].startswith(key) or (r["handle"] or "").lower() == key.lower()
    ]
    if not named:
        named = store.role_holders(conn, key, project)
    if not named:
        raise Refused(f"no live session of project '{project}' matches '{target}'")
    if len(named) > 1:
        names = ", ".join(store.display_name(r) for r in named)
        raise Refused(f"'{target}' matches {len(named)} sessions: {names}. Use a session id.")
    return named[0]


def ask(
    conn: sqlite3.Connection,
    caller_id: str,
    target: str = "",
    note: str = "",
    *,
    spawn: bool = True,
) -> Asked:
    """Check the rules and start the restart of ``target`` (default: the caller itself).

    Raises:
        Refused: when the session has no role, the caller's role does not allow it, the session
            is not hosted, or the role restarted too often in the last hour.
    """
    caller = store.get_session(conn, caller_id)
    if caller is None:
        raise Refused("you are not registered on the bus")
    old = find(conn, caller, target) if target.strip() else caller
    itself = old["session_id"] == caller["session_id"]
    held = (old["role"] or "").strip()
    project = caller["project_name"] or ""
    if not held:
        raise Refused("that session holds no role, so nothing would say what the new one is for")
    mine = config.resolve_role(caller["role"] or "", caller["cwd"], project)
    if mine is None or not mine.may_restart(held, itself=itself):
        what = "itself" if itself else f"the role '{held}'"
        entry = "self" if itself else held
        raise Refused(
            f"your role '{caller['role'] or ''}' may not restart {what}: "
            f'add restart = ["{entry}"] to its [roles] entry'
        )
    record = hosted(old)
    if record is None:
        raise Refused(
            "that session is not hosted by cabildo, which cannot close a terminal it does not own"
        )
    if store.restarts_since(conn, project, held) >= RESTARTS_PER_HOUR:
        raise Refused(f"the role '{held}' restarted {RESTARTS_PER_HOUR} times in the last hour")
    rid = store.log_restart(conn, project, held, old["session_id"], caller["session_id"], note)
    if spawn:
        subprocess.Popen(
            [sys.executable, "-m", "cabildo.restart", str(rid)],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    return Asked(rid, old["session_id"], held, itself)


def first_message(conn: sqlite3.Connection, old: sqlite3.Row, note: str, by: str) -> str:
    """What the new session reads first: the handoff, then the prompt of its role."""
    who = "itself" if by == old["session_id"] else f"session {by}"
    out = handoff.text(conn, old, time.time(), cause=f"restarted by {who}", note=note)
    spec = config.resolve_role(old["role"] or "", old["cwd"], old["project_name"])
    if spec is not None and spec.prompt.strip():
        out += f"\n\n{spec.prompt.strip()}"
    return out


def command_for(conn: sqlite3.Connection, old: sqlite3.Row, note: str, by: str) -> list[str]:
    """The command that starts the new session: a new conversation, the role's model, the
    handoff as its first message.
    """
    spec = config.resolve_role(old["role"] or "", old["cwd"], old["project_name"])
    out = [shutil.which(CLAUDE) or CLAUDE]
    if spec is not None and spec.model:
        out += ["--model", spec.model]
    out.append(first_message(conn, old, note, by))
    return out


def run(conn: sqlite3.Connection, restart_id: int) -> str:
    """The worker: close the old session, free its role, start the new one. Returns the detail.

    Raises:
        Refused: when the row is missing or the old session is no longer hosted.
    """
    row = conn.execute("SELECT * FROM restarts WHERE id=?", (restart_id,)).fetchone()
    old = store.get_session(conn, row["old_session"]) if row else None
    if row is None or old is None:
        raise Refused(f"no restart {restart_id}")
    record = hosted(old)
    if record is None:
        raise Refused("the session is no longer hosted")
    command = command_for(conn, old, row["note"], row["by_session"])
    heir = str(uuid.uuid4())
    command[1:1] = ["--session-id", heir]
    host_client.kill_session(record.id)
    deadline = time.monotonic() + EXIT_WAIT
    while _alive(record.pid) and time.monotonic() < deadline:
        time.sleep(0.5)
    from . import lifetime_store  # here: lifetime_store imports this module

    if not lifetime_store.processes(conn, old["session_id"]):
        store.end_session(conn, old["session_id"])
    env = {**host_client.clean_env(), ROLE_VAR: old["role"]}
    if row["by_session"] != row["old_session"]:
        env.pop("CABILDO_PARENT", None)  # the creator of the one who asked, not of this one
    new = host_client.start_session(command, cwd=record.cwd, env=env)
    from . import creation_store  # here: creation_store's imports come back to this module

    creation_store.replace(conn, old["session_id"], heir)
    return f"started {new.id} in {record.cwd}"


def main(argv: list[str]) -> int:
    """Run the worker for the restart ``argv[0]`` and record the outcome."""
    rid = int(argv[0])
    time.sleep(GRACE)
    conn = store.connect()
    try:
        try:
            detail = run(conn, rid)
        except (Refused, host_client.ClientError, OSError) as exc:
            store.finish_restart(conn, rid, "failed", str(exc))
            return 1
        store.finish_restart(conn, rid, "done", detail)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
