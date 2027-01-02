"""End a session another session started (GC-5, LIFE-7).

The daemon calls ``tick``. A session that an agent started, and that nobody kept, ends when it
has been idle with no role, claim, schedule, shell command, queued intent or session of its
own, and one of these holds:

- its job is done: its last message to its starter asks nothing (no ``?``), the starter has
  read it, and has sent nothing since; it has been idle for ``QUIET`` seconds;
- its starter has no session; it has been idle for ``QUIET`` seconds;
- it has been idle for ``[spawn] idle_end_hours`` (2 by default) and has no open question.

Only a person, or a role with ``keep``, keeps a session (``keep``). Ending never deletes the
conversation. Whoever started it is told why.

Its git worktree is removed when nothing in it would be lost.
"""

from __future__ import annotations

import sqlite3
import subprocess
import time
from collections.abc import Callable, Iterable
from pathlib import Path

from . import activity, config, creation_store, host, host_client, restart, store
from .workspace.sessions import config_dir

# Set by an older cabildo in the environment of a session that ends once its starter has the
# answer. Now the creation tree says it (``creation_store``).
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


def idle(session_id: str, pid: int, now: float, quiet: float = QUIET) -> bool:
    """Whether the session has done nothing for ``quiet`` seconds and nothing keeps it."""
    found = next(config_dir().glob(f"projects/*/{session_id}.jsonl"), Path("/nonexistent"))
    seen = activity.measure(session_id, pid, (session_id,), found, now=now)
    return seen.state in ("idle", "done") and not seen.keeps and now - seen.since >= quiet


def asking(conn: sqlite3.Connection, child: str, starter: str) -> bool:
    """Whether the last message of ``child`` to its starter has a ``?`` that nothing answers."""
    last = conn.execute(
        "SELECT id, body FROM messages WHERE from_session=? AND to_session=? "
        "ORDER BY id DESC LIMIT 1",
        (child, starter),
    ).fetchone()
    if last is None or "?" not in last["body"]:
        return False
    return not conn.execute(
        "SELECT 1 FROM messages WHERE from_session=? AND to_session=? AND id>?",
        (starter, child, last["id"]),
    ).fetchone()


def has_session(conn: sqlite3.Connection, conversation: str) -> bool:
    """Whether ``conversation`` has a running session, for the bus or for the life table."""
    return bool(
        conn.execute(
            "SELECT 1 FROM life_sessions WHERE conversation=? AND ended_at IS NULL",
            (conversation,),
        ).fetchone()
        or conn.execute(
            "SELECT 1 FROM sessions WHERE session_id=? AND status='active'", (conversation,)
        ).fetchone()
    )


def why_ended(
    conn: sqlite3.Connection,
    child: str,
    starter: str,
    when: float,
    is_idle: Callable[..., bool],
    pid: int,
) -> str:
    """The reason to end ``child``, or ``""`` when it goes on (LIFE-7)."""
    if is_idle(child, pid, when):
        if answered(conn, child, starter):
            return "you have its answer"
        if not has_session(conn, starter):
            return "its creator has no session"
    hours = config.idle_end_hours()
    if hours and not asking(conn, child, starter) and is_idle(child, pid, when, hours * 3600):
        return f"it was idle for {hours:g} hours with no open question"
    return ""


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


def _ends_for(
    conn: sqlite3.Connection, child: str, record: host.Record, ends: Callable[[int], bool]
) -> str:
    """The creator that ``child`` ends for, or ``""`` when cabildo does not end it.

    It ends only its first session: one that a person resumed stays. A child of an older
    cabildo has no creator stored: its environment and the host record say it.
    """
    creator = creation_store.creator_of(conn, child)
    if not creator:
        return record.parent if record.parent and ends(record.pid) else ""
    if creation_store.kept(conn, child):
        return ""
    count = conn.execute(
        "SELECT COUNT(*) FROM life_sessions WHERE conversation=?", (child,)
    ).fetchone()[0]
    return creator if count <= 1 else ""


def _has_running_child(conn: sqlite3.Connection, session_id: str) -> bool:
    return any(
        conn.execute(
            "SELECT 1 FROM life_sessions WHERE conversation=? AND ended_at IS NULL", (c,)
        ).fetchone()
        for c in creation_store.children(conn, session_id)
    )


def tick(
    conn: sqlite3.Connection,
    *,
    now: float | None = None,
    sessions: Callable[[], list[host.Record]] = host_client.list_sessions,
    kill: Callable[[str], None] = host_client.kill_session,
    ends: Callable[[int], bool] = marked,
    is_idle: Callable[..., bool] = idle,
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
        row = conn.execute(
            "SELECT session_id FROM sessions WHERE claude_pid=? AND status='active' "
            "ORDER BY last_seen_at DESC LIMIT 1",
            (record.pid,),
        ).fetchone()
        if row is None:
            continue
        child = str(row["session_id"])
        starter = _ends_for(conn, child, record, ends)
        if (
            not starter
            or child in starters
            or _has_running_child(conn, child)
            or _queued(conn, child)
        ):
            continue
        reason = why_ended(conn, child, starter, when, is_idle, record.pid)
        if not reason:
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
        told = starter if has_session(conn, starter) else creation_store.report_to(conn, child, "")
        store.post_message(
            conn,
            from_session=DAEMON_SESSION,
            from_handle=DAEMON_HANDLE,
            body=f"{name} ended: {reason}. {tree}".strip(),
            to_session=told or store.HUMAN_SESSION,
            auto=True,
        )
        log(f"finishing: ended {name}: {reason}. {tree}".strip())
        ended += 1
    return ended
