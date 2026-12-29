"""``ending``: a session ends itself, with no replacement.

``end_session`` is for a session that has nothing left to do. It checks that the caller's Claude
process is the one it names, then starts a detached worker (``python -m cabildo.ending``). The
worker waits ``GRACE`` seconds, so the call that asked can return and the turn can finish, and
then ends the session: through the cabildo host when the host owns it (the terminal closes),
otherwise with SIGTERM to the Claude process (the terminal returns to its shell).

A session that holds a role of a project with ``[roles] autostart = true`` and a ``keep`` above
the live holders is started again by the daemon. ``ask`` says so in ``Ended.warning``.
"""

from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from . import config, host_client, restart, store

GRACE = 3.0  # seconds before the worker ends the session


class Refused(Exception):
    """The session cannot be ended from here. The message says why."""


@dataclass(frozen=True)
class Ended:
    """An accepted end: how it will happen and what the caller should know."""

    session_id: str
    how: str  # "host" (the host hangs it up) or "signal" (SIGTERM to the Claude process)
    pid: int
    warning: str = ""


def _is_claude(pid: int) -> bool:
    """Whether ``pid`` is a Claude Code process, read from its command line."""
    try:
        cmd = (
            Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        )
    except OSError:
        return False
    return "claude" in cmd.lower()


def _restarted_by_daemon(conn: sqlite3.Connection, row: sqlite3.Row) -> str:
    """A warning when the daemon would start this session again, else ''."""
    role = (row["role"] or "").strip()
    cwd, project = row["cwd"], row["project_name"] or ""
    if not role or not config.roles_autostart(cwd, project):
        return ""
    spec = config.resolve_role(role, cwd, project)
    if spec is None or spec.keep <= 0:
        return ""
    return (
        f"the role {role} has keep = {spec.keep} and autostart is on, so the daemon starts "
        "a session for it again"
    )


def ask(conn: sqlite3.Connection, session_id: str, *, spawn: bool = True) -> Ended:
    """Check that the session may end and start the worker that ends it.

    Raises:
        Refused: when the session is not registered, or its Claude process is not known.
    """
    row = store.get_session(conn, session_id)
    if row is None:
        raise Refused("you are not registered on the bus")
    pid = int(row["claude_pid"] or 0)
    if pid <= 0 or not restart._alive(pid) or not _is_claude(pid):
        raise Refused("cabildo does not know which Claude process runs this session")
    from . import in_use  # local: in_use imports this module

    in_use.forget(conn, session_id)
    record = restart.hosted(row)
    how, host_id = ("host", record.id) if record is not None else ("signal", "")
    if spawn:
        subprocess.Popen(
            [sys.executable, "-m", "cabildo.ending", str(pid), host_id],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    return Ended(session_id, how, pid, _restarted_by_daemon(conn, row))


def run(pid: int, host_id: str, *, sleep=time.sleep) -> None:
    """Wait ``GRACE`` seconds, then end the session: hang up in the host, or send SIGTERM."""
    sleep(GRACE)
    if host_id:
        host_client.kill_session(host_id)
        return
    if restart._alive(pid) and _is_claude(pid):
        os.kill(pid, signal.SIGTERM)


def main(argv: list[str]) -> int:
    """``python -m cabildo.ending <pid> [<host id>]``."""
    run(int(argv[0]), argv[1] if len(argv) > 1 else "")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
