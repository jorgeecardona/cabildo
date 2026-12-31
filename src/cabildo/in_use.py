"""The sessions in use, by folder, so that opening cabildo there resumes them (SWITCH-20).

The list is read from the stored sessions (``lifetime_store``), which the hooks and the session
host write as things happen, so a power loss keeps it. A conversation ended on purpose has
``do_not_resume``; one whose process just went away does not. When a workspace starts, those
below its folder that have no process are resumed with ``claude --resume``, one at a time, in the
session host, with no prompt. ``in_use_model`` is one of them.
"""

from __future__ import annotations

import contextlib
import shutil
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import config, ending, host_client, lifetime_store, procs, restart, store, transcript

KEEP_DAYS = 30  # a row not seen for this long is not resumed
IDLE_DAYS = 2  # a running session with no turn for this long leaves the list
# The reasons of Claude's SessionEnd hook that mean the person ended the session.
PURPOSE = ("prompt_input_exit", "clear", "logout")


@dataclass(frozen=True)
class Record:
    """A conversation to resume."""

    session_id: str
    cwd: str
    project: str
    role: str
    pid: int


def _claude_runs(pid: int) -> bool:
    return pid > 0 and restart._alive(pid) and ending._is_claude(pid)


def headless(pid: int) -> bool:
    """Whether ``pid`` is a ``claude -p`` run: a task, not a session to resume."""
    try:
        args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    return b"-p" in args or b"--print" in args


def idle(session_id: str, now: float | None = None) -> bool:
    """Whether the conversation had no turn for ``IDLE_DAYS``, or has no transcript.

    Claude writes the transcript only on a turn, so its age is the time without one.
    """
    path = next(transcript.transcript_root().glob(f"*/{session_id}.jsonl"), None)
    if path is None:
        return True
    return (time.time() if now is None else now) - path.stat().st_mtime > IDLE_DAYS * 86400


def forget(conn: sqlite3.Connection, *session_ids: str) -> None:
    """These conversations were ended on purpose: cabildo does not resume them."""
    for sid in filter(None, session_ids):
        with contextlib.suppress(ImportError):  # a wrong musil does not stop the caller (REL-13)
            lifetime_store.stop_resuming(conn, sid)


def forget_quietly(*session_ids: str) -> None:
    """``forget`` for a caller that must go on when the bus cannot be read."""
    try:
        conn = store.connect()
        try:
            forget(conn, *session_ids)
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        pass


def _below(path: str, folder: str) -> bool:
    return bool(path) and Path(path).resolve().is_relative_to(Path(folder).resolve())


def alive(r: Record) -> bool:
    """Whether a process runs the conversation of this row."""
    return procs.resumes(r.session_id) or _claude_runs(r.pid)


def _resumable(conn: sqlite3.Connection) -> list[Record]:
    """The last session of each conversation that may be resumed, the newest first.

    Not one that was ended on purpose, not seen for ``KEEP_DAYS``, or idle for ``IDLE_DAYS``
    when it was last seen.
    """
    rows = conn.execute(
        "SELECT l.conversation, l.pid, l.ended_at, s.cwd, s.project, s.role, s.last_seen_at "
        "FROM life_sessions l JOIN sessions s ON s.session_id = l.conversation "
        "LEFT JOIN conversations c ON c.conversation = l.conversation "
        "WHERE l.id = (SELECT MAX(id) FROM life_sessions x WHERE x.conversation = l.conversation) "
        "AND COALESCE(c.do_not_resume, 0) = 0 AND s.client = 'claude' AND s.last_seen_at > ? "
        "ORDER BY s.last_seen_at DESC, l.conversation",
        (time.time() - KEEP_DAYS * 86400,),
    ).fetchall()
    return [
        Record(
            r["conversation"],
            r["cwd"] or "",
            r["project"] or "",
            r["role"] or "",
            0 if r["ended_at"] is not None else int(r["pid"]),
        )
        for r in rows
        if not idle(r["conversation"], r["last_seen_at"])
    ]


def pending(
    conn: sqlite3.Connection, folder: str, runs: Callable[[Record], bool] = alive
) -> list[Record]:
    """The sessions to resume when a workspace starts in ``folder``.

    One counts when its folder, or its repo (a worktree can be elsewhere), is ``folder`` or
    below it, and no process runs it.
    """
    return [
        r
        for r in _resumable(conn)
        if (_below(r.cwd, folder) or _below(r.project, folder)) and not runs(r)
    ]


def pending_roles(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    """``(repo, role)`` of each session that waits to be resumed."""
    return {(r.project, r.role) for r in _resumable(conn) if r.role and not alive(r)}


def drop_full_roles(conn: sqlite3.Connection, session_id: str) -> list[str]:
    """Take from a session the roles that live sessions already fill (SWITCH-21)."""
    row = store.get_session(conn, session_id)
    if row is None:
        return []
    project = row["project_name"] or ""
    dropped: list[str] = []
    for key in sorted(store.held_roles(conn, session_id)):
        spec = config.resolve_role(key, row["cwd"], project)
        if spec is None or spec.max <= 0:
            continue
        holders = store.role_holders(conn, key, project, ids=[session_id])
        if len(holders) < spec.max:
            continue
        if store.role_key(row["role"] or "") == key:
            store.set_role(conn, session_id, None)
        for tag in store.tags_of(conn, session_id):
            if store.role_key(tag) == key:
                meta = conn.execute(
                    "SELECT meta_key FROM session_tags WHERE session_ids LIKE ? "
                    "ORDER BY id DESC LIMIT 1",
                    (f'%"{session_id}"%',),
                ).fetchone()
                store.log_tag_change(conn, meta["meta_key"], [session_id], tag, "remove", None)
        dropped.append(key)
    return dropped


def start_resumed(
    session_id: str,
    cwd: str,
    prompt: str = "",
    command: Callable[..., tuple[str, ...]] | None = None,
    start: Callable[..., object] | None = None,
) -> str:
    """Run ``claude --resume`` in the session host. Returns why it did not start, or ``""``.

    ``command`` adds the launch flags of the workspace. With no ``prompt`` the session waits.
    """
    if not Path(cwd).is_dir():
        return f"its folder is gone: {cwd}"
    if not next(transcript.transcript_root().glob(f"**/{session_id}.jsonl"), None):
        return "it has no transcript"
    claude = shutil.which("claude") or "claude"
    cmd = (command or (lambda *a: a))(claude, "--resume", session_id)
    try:
        (start or host_client.start_session)(
            [*cmd, prompt] if prompt else list(cmd),
            cwd=cwd,
            env=host_client.clean_env(),
            keep=True,
        )
    except host_client.Refused as exc:
        return str(exc)
    return ""
