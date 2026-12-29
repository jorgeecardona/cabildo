"""End a session another session started, once its starter has the answer (GC-5).

The daemon calls ``tick``. A started session ends when all of these hold:

- it was started to be ended (``sibling_start`` without ``keep``);
- its last message to its starter asks nothing (no ``?``), the starter has read it, and has
  sent nothing since;
- it has been idle for ``QUIET`` seconds with no role, claim, schedule, shell command,
  queued intent or session of its own.

Its git worktree is removed when nothing in it would be lost.
"""

from __future__ import annotations

import sqlite3
import subprocess
import time
from collections.abc import Callable, Iterable
from pathlib import Path

from . import activity, host, host_client, restart, store
from .workspace.sessions import config_dir

# In the environment of a session that cabildo ends once its starter has the answer.
ENDS_VAR = "CABILDO_ENDS"
QUIET = 300.0  # seconds idle before it ends
EXIT_WAIT = 10.0  # seconds to wait for the process before its worktree is removed


def marked(pid: int) -> bool:
    """Whether the process was started with ``ENDS_VAR``; False when it cannot be read."""
    try:
        environ = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return False
    return f"{ENDS_VAR}=1".encode() in environ.split(b"\0")


def idle(session_id: str, pid: int, now: float) -> bool:
    """Whether the session has done nothing for ``QUIET`` seconds and nothing keeps it."""
    found = next(config_dir().glob(f"projects/*/{session_id}.jsonl"), Path("/nonexistent"))
    seen = activity.measure(session_id, pid, (session_id,), found, now=now)
    return seen.state in ("idle", "done") and not seen.keeps and now - seen.since >= QUIET


def answered(conn: sqlite3.Connection, child: str, parent: str) -> bool:
    """Whether the starter has the answer and has asked for nothing more."""
    last = conn.execute(
        "SELECT m.id, m.body, m.created_at, r.read_at FROM messages m "
        "LEFT JOIN reads r ON r.message_id=m.id AND r.session_id=m.to_session "
        "WHERE m.from_session=? AND m.to_session=? ORDER BY m.id DESC LIMIT 1",
        (child, parent),
    ).fetchone()
    if last is None or last["read_at"] is None or "?" in last["body"]:
        return False
    return not conn.execute(
        "SELECT 1 FROM messages WHERE from_session=? AND to_session=? AND id>?",
        (parent, child, last["id"]),
    ).fetchone()


def _git(cwd: str, *args: str) -> str | None:
    """The output of a git command in ``cwd``, or None when it fails."""
    try:
        done = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=60, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def remove_worktree(cwd: str, in_use: Iterable[str]) -> str:
    """Remove the linked git worktree that holds ``cwd`` when nothing in it would be lost.

    Returns what happened, for the starter. "" when ``cwd`` is not in a linked worktree.
    """
    dirs = _git(cwd, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir")
    top = _git(cwd, "rev-parse", "--show-toplevel")
    if not dirs or not top or len(set(dirs.splitlines())) == 1:
        return ""
    common = dirs.splitlines()[1]
    if any(Path(other).is_relative_to(top) for other in in_use if other):
        return f"Worktree {top} stays: another session is in it."
    if _git(cwd, "status", "--porcelain") != "":
        return f"Worktree {top} stays: it has uncommitted files."
    if not _git(cwd, "for-each-ref", "--count=1", "--contains", "HEAD"):
        return f"Worktree {top} stays: its HEAD is on no branch."
    if _git(common, "--git-dir", common, "worktree", "remove", top) is None:
        return f"Worktree {top} stays: git could not remove it."
    return f"Worktree {top} removed."


def _queued(conn: sqlite3.Connection, session_id: str) -> bool:
    return bool(
        conn.execute(
            "SELECT 1 FROM intents WHERE from_session=? AND status IN ('pending','running')",
            (session_id,),
        ).fetchone()
    )


def tick(
    conn: sqlite3.Connection,
    *,
    now: float | None = None,
    sessions: Callable[[], list[host.Record]] = host_client.list_sessions,
    kill: Callable[[str], None] = host_client.kill_session,
    ends: Callable[[int], bool] = marked,
    is_idle: Callable[[str, int, float], bool] = idle,
    alive: Callable[[int], bool] = restart._alive,
    log: Callable[[str], None] = lambda _m: None,
) -> int:
    """End every started session whose starter has the answer. Returns how many ended."""
    from .daemon import DAEMON_HANDLE, DAEMON_SESSION  # local: daemon imports this module

    when = time.time() if now is None else now
    records = sessions()
    starters = {r.parent for r in records if r.parent}
    ended = 0
    for record in records:
        if not record.parent or not ends(record.pid):
            continue
        row = conn.execute(
            "SELECT session_id FROM sessions WHERE claude_pid=? AND status='active' "
            "ORDER BY last_seen_at DESC LIMIT 1",
            (record.pid,),
        ).fetchone()
        if row is None:
            continue
        child = str(row["session_id"])
        if (
            child in starters
            or _queued(conn, child)
            or not answered(conn, child, record.parent)
            or not is_idle(child, record.pid, when)
        ):
            continue
        name = store.display_name(store.get_session(conn, child), child)
        others = [r["cwd"] for r in store.active_sessions(conn, exclude=child)]
        others += [r.cwd for r in records if r.id != record.id]
        try:
            kill(record.id)
        except host_client.ClientError as exc:
            log(f"finishing: {name}: {exc}")
            continue
        deadline = time.monotonic() + EXIT_WAIT
        while alive(record.pid) and time.monotonic() < deadline:
            time.sleep(0.2)
        tree = remove_worktree(record.cwd, others)
        store.post_message(
            conn,
            from_session=DAEMON_SESSION,
            from_handle=DAEMON_HANDLE,
            body=f"{name} ended: you have its answer. {tree}".strip(),
            to_session=record.parent,
            auto=True,
        )
        log(f"finishing: ended {name}. {tree}".strip())
        ended += 1
    return ended
