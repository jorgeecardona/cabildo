"""The stored sessions of each conversation, changed only through the model (LIFE-1).

``lifetime.MODEL`` says which changes are allowed and ``musil.machine.Machine`` runs them on the
tables ``life_sessions`` (one row for each session), ``life_processes`` (the processes of an
open one) and ``conversations`` (``do_not_resume``). This module is the only writer of all
three. A unique index allows one open session for each conversation (P-6); a second process
that a person starts joins it, and the session ends when the last one exits.

The functions raise ``musil.machine.Refused`` or ``musil.machine.Conflict`` and write nothing.
``lifetime`` imports ``musil``, so it is imported inside the functions (REL-13).
"""

from __future__ import annotations

import sqlite3
import time
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING

from . import ending, procs, restart, store

if TYPE_CHECKING:
    from .lifetime import Life

STARTING_GRACE = 60.0  # a session with no process id yet is taken as running this long


def has_transcript(conversation: str, config_dir: str = "") -> bool:
    """Whether Claude has a transcript of the conversation, so a resume has something to load."""
    if config_dir:
        root = Path(config_dir) / "projects"
    else:
        from .workspace.sessions import config_dir as default_dir

        root = default_dir() / "projects"
    return any(root.glob(f"*/{conversation}.jsonl"))


class ConversationStore:
    """The ``musil.machine.Store`` of one conversation."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        conversation: str,
        config_dir: str = "",
        process: int = 0,
    ) -> None:
        """Read and write the rows of ``conversation`` through ``conn``.

        ``process`` is the pid that ``join`` adds or ``leave`` removes.
        """
        self.conn = conn
        self.process = process
        self.conversation = conversation
        self.config_dir = config_dir

    def load(self) -> Life:
        """The current state."""
        from .lifetime import DOWN, ENDED, NEW, STARTING, Life

        last = self.conn.execute(
            "SELECT state, holds_role, ended_at, stuck_at FROM life_sessions WHERE conversation=? "
            "ORDER BY id DESC LIMIT 1",
            (self.conversation,),
        ).fetchone()
        flag = self.conn.execute(
            "SELECT do_not_resume FROM conversations WHERE conversation=?", (self.conversation,)
        ).fetchone()
        count = self.conn.execute(
            "SELECT COUNT(*) FROM life_processes WHERE conversation=?", (self.conversation,)
        ).fetchone()[0]
        up = last is not None and last["ended_at"] is None
        state = NEW
        if last is not None:
            state = last["state"] if up or last["state"] in DOWN else ENDED
        return Life(
            state=state,
            transcript=has_transcript(self.conversation, self.config_dir),
            holds_role=bool(last is not None and last["ended_at"] is None and last["holds_role"]),
            do_not_resume=bool(flag is not None and flag["do_not_resume"]),
            others=max(0, count - 1) if up else 0,
            stuck=bool(last is not None and up and last["stuck_at"] is not None),
            # a hook moves a session out of ``starting``, and that ends the row of failures
            failed_starts=self._failed_starts() if state == STARTING or state in DOWN else 0,
        )

    def _failed_starts(self) -> int:
        """How many of the latest sessions, one after another, never got a hook."""
        from .lifetime import MAX_FAILED_STARTS, START_FAILED

        rows = self.conn.execute(
            "SELECT state, ended_at FROM life_sessions WHERE conversation=? "
            "ORDER BY id DESC LIMIT ?",
            (self.conversation, MAX_FAILED_STARTS + 1),
        ).fetchall()
        count = 0
        for r in rows:
            if r["ended_at"] is None:
                continue
            if r["state"] != START_FAILED:
                break
            count += 1
        return min(count, MAX_FAILED_STARTS)

    def compare_and_set(self, expected: Life, new: Life) -> bool:
        """Write ``new`` if the state still equals ``expected``, in one transaction."""
        from .lifetime import UP

        self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self.load() != expected:
                self.conn.rollback()
                return False
            self._write(expected.state in UP, new, up=new.state in UP)
            if new.others > expected.others:
                _add(self.conn, self.conversation, self.process)
            elif new.others < expected.others:
                _remove(self.conn, self.conversation, self.process)
            self.conn.commit()
        except sqlite3.IntegrityError:  # a second open session
            self.conn.rollback()
            return False
        except BaseException:
            self.conn.rollback()
            raise
        return True

    def _write(self, was_up: bool, new: Life, *, up: bool) -> None:
        now = time.time()
        if up and not was_up:
            self.conn.execute(
                "INSERT INTO life_sessions (conversation, state, holds_role, started_at) "
                "VALUES (?,?,?,?)",
                (self.conversation, new.state, new.holds_role, now),
            )
        elif was_up:
            self.conn.execute(
                "UPDATE life_sessions SET state=?, holds_role=?, ended_at=?, "
                "stuck_at=CASE WHEN ? THEN COALESCE(stuck_at, ?) END, "
                "told_at=CASE WHEN ? THEN told_at END, "
                "waits_for=CASE WHEN ?='waiting' THEN waits_for ELSE '' END, "
                "interrupted_at=CASE WHEN ?='idle' THEN interrupted_at END "
                "WHERE conversation=? AND ended_at IS NULL",
                (
                    new.state,
                    new.holds_role,
                    None if up else now,
                    new.stuck,
                    now,
                    up,
                    new.state,
                    new.state,
                    self.conversation,
                ),
            )
        if was_up and not up:  # an ended session holds no claim
            self.conn.execute(
                "DELETE FROM life_processes WHERE conversation=?", (self.conversation,)
            )
            self.conn.execute("DELETE FROM claims WHERE holder_session=?", (self.conversation,))
        self.conn.execute(
            "INSERT INTO conversations (conversation, do_not_resume) VALUES (?,?) "
            "ON CONFLICT (conversation) DO UPDATE SET do_not_resume=excluded.do_not_resume, "
            "deleted_at=CASE WHEN ? THEN NULL ELSE deleted_at END",
            (self.conversation, new.do_not_resume, up),
        )


def apply(
    conn: sqlite3.Connection,
    conversation: str,
    action: str,
    config_dir: str = "",
    process: int = 0,
) -> Life:
    """Run one action of the model on a conversation and return the new state."""
    from musil.machine import Machine

    from .lifetime import MODEL

    return Machine(MODEL, ConversationStore(conn, conversation, config_dir, process)).apply(action)


def _open(conn: sqlite3.Connection, conversation: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT state, holds_role, role, pid, started_at, stuck_at FROM life_sessions "
        "WHERE conversation=? AND ended_at IS NULL",
        (conversation,),
    ).fetchone()


def _claude(pid: int) -> bool:
    """Whether the process is alive and is a Claude, so a reused process id does not count."""
    return pid > 0 and restart._alive(pid) and ending._is_claude(pid)


def set_pid(conn: sqlite3.Connection, conversation: str, pid: int) -> None:
    """Record the process of the open session, to see later whether it is gone."""
    conn.execute(
        "UPDATE life_sessions SET pid=? WHERE conversation=? AND ended_at IS NULL",
        (pid, conversation),
    )
    conn.commit()


def _add(conn: sqlite3.Connection, conversation: str, pid: int) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO life_processes (conversation, pid, start, seen_at) "
        "VALUES (?,?,?,?)",
        (conversation, pid, procs.start_id(pid), time.time()),
    )


def _remove(conn: sqlite3.Connection, conversation: str, pid: int) -> None:
    conn.execute("DELETE FROM life_processes WHERE conversation=? AND pid=?", (conversation, pid))


def _same(pid: int, start: str) -> bool:
    """Whether the recorded process still runs: alive, and not another one with its pid."""
    if not start:  # no /proc: the name is all there is
        return _claude(pid)
    return restart._alive(pid) and procs.start_id(pid) == start


def processes(conn: sqlite3.Connection, conversation: str) -> list[int]:
    """The recorded processes of the open session that still run, the first one first."""
    return [
        r["pid"]
        for r in conn.execute(
            "SELECT pid, start FROM life_processes WHERE conversation=? ORDER BY seen_at, pid",
            (conversation,),
        )
        if _same(r["pid"], r["start"])
    ]


def run_by(conn: sqlite3.Connection, pid: int) -> str:
    """The conversation that a hook recorded for process ``pid``, or ``""``."""
    for r in conn.execute(
        "SELECT conversation, start FROM life_processes WHERE pid=? ORDER BY seen_at DESC",
        (pid,),
    ):
        if _same(pid, r["start"]):
            return r["conversation"]
    return ""


def _drop(conn: sqlite3.Connection, conversation: str, pid: int) -> bool:
    """Forget one process of a session that others run. False when it was the only one.

    The session row and the bus row then name a process that stays.
    """
    from musil.machine import Refused

    try:
        apply(conn, conversation, "leave", process=pid)
    except Refused:
        return False
    stays = conn.execute(
        "SELECT pid FROM life_processes WHERE conversation=? ORDER BY seen_at, pid", (conversation,)
    ).fetchone()["pid"]
    conn.execute(
        "UPDATE life_sessions SET pid=? WHERE conversation=? AND ended_at IS NULL AND pid=?",
        (stays, conversation, pid),
    )
    conn.execute(
        "UPDATE sessions SET claude_pid=?, owner_pid=? WHERE session_id=? AND claude_pid=?",
        (stays, stays, conversation, pid),
    )
    conn.commit()
    return True


def _record(conn: sqlite3.Connection, conversation: str, pid: int) -> None:
    """Record that ``pid`` runs the open session, and ``join`` it if another process does too."""
    row = _open(conn, conversation)
    known = conn.execute(
        "SELECT pid, start FROM life_processes WHERE conversation=?", (conversation,)
    ).fetchall()
    for r in known:
        if not _same(r["pid"], r["start"]) and not _drop(conn, conversation, r["pid"]):
            _remove(conn, conversation, r["pid"])
    now = [
        r["pid"]
        for r in conn.execute(
            "SELECT pid FROM life_processes WHERE conversation=?", (conversation,)
        )
    ]
    if pid in now:
        conn.commit()
        return
    first = int(row["pid"]) if row is not None else 0
    if not now and first != pid and _claude(first):  # recorded by an older cabildo
        _add(conn, conversation, first)
        now = [first]
    if now:
        apply(conn, conversation, "join", process=pid)
        conn.execute("UPDATE life_processes SET warned=0 WHERE conversation=?", (conversation,))
        _told_of_second(conn, conversation, now[0], pid)
    else:
        _add(conn, conversation, pid)
        set_pid(conn, conversation, pid)
    conn.commit()


def _told_of_second(conn: sqlite3.Connection, conversation: str, first: int, pid: int) -> None:
    """Tell the person at the desktop. Each process is told by its own hooks (``warning``)."""
    from . import desktop

    desktop.notify(
        "cabildo: two processes on one conversation",
        f"Conversation {conversation[:8]} runs in process {first} and now in process {pid}. "
        "Both write to one transcript. Close one of them.",
        urgent=True,
    )


def warning(conn: sqlite3.Connection, conversation: str, pid: int) -> str:
    """The text to show process ``pid`` once when other processes run its conversation."""
    others = [p for p in processes(conn, conversation) if p != pid]
    if not others:
        return ""
    cur = conn.execute(
        "UPDATE life_processes SET warned=1 WHERE conversation=? AND pid=? AND warned=0",
        (conversation, pid),
    )
    conn.commit()
    if not cur.rowcount:
        return ""
    return (
        f"⚠ cabildo: this conversation also runs in process {', '.join(map(str, others))}. "
        "Both processes write to one transcript and share its claims and role. "
        "Tell the person, and ask them to close one of the two."
    )


def runs(conn: sqlite3.Connection, conversation: str) -> bool:
    """Whether a process runs the conversation now, as far as cabildo can see it."""
    if procs.resumes(conversation) or processes(conn, conversation):
        return True
    row = _open(conn, conversation)
    if row is not None:
        if row["pid"]:
            return _claude(int(row["pid"]))
        return time.time() - row["started_at"] < STARTING_GRACE
    # a session that an older cabildo started has no row: the bus knows its process
    if latest(conn, conversation) is not None:
        return False
    bus = conn.execute(
        "SELECT claude_pid FROM sessions WHERE session_id=? AND status='active'", (conversation,)
    ).fetchone()
    return bus is not None and _claude(int(bus["claude_pid"] or 0))


def resume(
    conn: sqlite3.Connection, conversation: str, *, keep: bool = False, config_dir: str = ""
) -> None:
    """Open a session on a conversation that has a transcript and no running process.

    ``keep`` is for a resume that cabildo decides by itself: it is refused for a conversation
    that a person ended. Without it, a person asked, and that lifts ``do_not_resume``.

    Raises:
        musil.machine.Refused: a process runs it, it has no transcript, or ``keep`` and it
            must not be resumed.
    """
    from musil.machine import Refused

    if runs(conn, conversation):
        msg = f"conversation {conversation[:8]} already has a session"
        raise Refused(msg)
    if _open(conn, conversation) is not None:  # its process is gone, and nobody saw it
        exited(conn, conversation, 0, lost=True)
    apply(conn, conversation, "keep_resume" if keep else "resume", config_dir)


def previous(conn: sqlite3.Connection, conversation: str, pid: int) -> str:
    """The conversation that process ``pid`` ran just before ``conversation``, or ``""``.

    ``/clear`` links the two nowhere else, so the process is the link.
    """
    if pid <= 0:
        return ""
    row = conn.execute(
        "SELECT conversation FROM life_sessions WHERE pid=? AND conversation<>? "
        "AND (ended_at IS NULL OR ended_at>=?) ORDER BY id DESC LIMIT 1",
        (pid, conversation, time.time() - store.CLEAR_WINDOW),
    ).fetchone()
    return row["conversation"] if row else ""


def _leave_others(conn: sqlite3.Connection, conversation: str, pid: int) -> None:
    """A process is in at most one open session: take ``pid`` off its other conversations.

    It switched with ``/clear`` or ``/resume``, and the ``SessionEnd`` hook, which has 1.5 s,
    can be lost.
    """
    others = conn.execute(
        "SELECT conversation FROM life_sessions WHERE ended_at IS NULL AND pid=? "
        "AND conversation<>? UNION SELECT conversation FROM life_processes WHERE pid=? "
        "AND conversation<>?",
        (pid, conversation, pid, conversation),
    ).fetchall()
    for each in others:
        exited(conn, each["conversation"], pid, clean=True)


def seen(conn: sqlite3.Connection, conversation: str, pid: int) -> None:
    """A hook reported a session: open its row if it has none, and record its process and the
    role the bus has for it.
    """
    if _open(conn, conversation) is None:
        state = ConversationStore(conn, conversation).load()
        apply(conn, conversation, "resume" if state.transcript else "start")
    if pid > 0:
        _leave_others(conn, conversation, pid)
        _record(conn, conversation, pid)
    _seat(conn, conversation)


def _seat(conn: sqlite3.Connection, conversation: str) -> None:
    """Make the role of the open session match the bus: a resumed session, or an older cabildo,
    has it on the bus row only. A role that filled in the meantime is taken off (LIFE-1).
    """
    row = _open(conn, conversation)
    bus = store.get_session(conn, conversation)
    if row is None or bus is None:
        return
    role = bus["role"] or ""
    if store.role_key(role) == store.role_key(row["role"]):
        return
    if not role:
        set_role(conn, conversation, None)
        return
    why = store.take_role(conn, conversation, role, bus["responsibilities"])
    if why:
        store.set_role(conn, conversation, None)
        store.post_message(
            conn,
            from_session="cabildo",
            from_handle=None,
            to_session=conversation,
            body=f"You do not have the role {role} any more. {why}",
        )


def latest(conn: sqlite3.Connection, conversation: str) -> sqlite3.Row | None:
    """The row of the open session of a conversation, or of its last one."""
    return conn.execute(
        "SELECT conversation, role, pid, ended_at, id FROM life_sessions WHERE conversation=? "
        "ORDER BY id DESC LIMIT 1",
        (conversation,),
    ).fetchone()


def process_runs(conn: sqlite3.Connection, life: sqlite3.Row, client: str | None) -> bool:
    """Whether the process of an open session row still runs that session.

    A newer open row with the same process id replaced it: one process runs one conversation.
    """
    pid = int(life["pid"])
    if len(processes(conn, life["conversation"])) > 1:
        return True
    newer = conn.execute(
        "SELECT 1 FROM life_sessions WHERE pid=? AND id>? AND ended_at IS NULL",
        (pid, life["id"]),
    ).fetchone()
    if newer is not None:
        return False
    return _claude(pid) if (client or "claude") == "claude" else restart._alive(pid)


def put_role(conn: sqlite3.Connection, conversation: str, role: str | None) -> None:
    """``take_role`` or ``release_role`` on the open session, inside the caller's transaction."""
    conn.execute(
        "UPDATE life_sessions SET role=?, holds_role=? WHERE conversation=? AND ended_at IS NULL",
        (role or "", bool(role), conversation),
    )


_STATE_AFTER = {"prompt": "working", "rest": "idle", "wait": "waiting"}


def turn(conn: sqlite3.Connection, conversation: str, action: str) -> None:
    """Record what the session is doing: ``prompt``, ``rest`` or ``wait``.

    It writes nothing for a conversation with no open session, or one already in that state:
    the hooks call it often.
    """
    row = _open(conn, conversation)
    if row is not None and (row["state"] != _STATE_AFTER[action] or row["stuck_at"] is not None):
        apply(conn, conversation, action)


def starting_since(conn: sqlite3.Connection, conversation: str) -> float:
    """When the open session began, while no hook of it has reported. Else 0."""
    row = _open(conn, conversation)
    return row["started_at"] if row is not None and row["state"] == "starting" else 0.0


def open_sessions(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """The open row of each session, with what the daemon needs to see that it is stuck."""
    return conn.execute(
        "SELECT conversation, state, pid, started_at, waits_since, stuck_at FROM life_sessions "
        "WHERE ended_at IS NULL ORDER BY id"
    ).fetchall()


def unreported(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """The sessions that failed, crashed or were lost and that nobody was told about."""
    return conn.execute(
        "SELECT id, conversation, state, pid, ended_at FROM life_sessions "
        "WHERE ended_at IS NOT NULL AND told_at IS NULL "
        "AND state IN ('start_failed', 'crashed', 'lost') ORDER BY id"
    ).fetchall()


def told_end(conn: sqlite3.Connection, row_id: int) -> None:
    """Someone was told how this session ended, so it is not told again."""
    conn.execute("UPDATE life_sessions SET told_at=? WHERE id=?", (time.time(), row_id))
    conn.commit()


def interrupted(conn: sqlite3.Connection, conversation: str) -> None:
    """A person pressed Esc: the session is idle, and the daemon may report it."""
    turn(conn, conversation, "rest")
    set_interrupted(conn, conversation, time.time())


def set_interrupted(conn: sqlite3.Connection, conversation: str, when: float | None) -> None:
    """``None`` once it is reported, so one interrupt is reported once."""
    conn.execute(
        "UPDATE life_sessions SET interrupted_at=? WHERE conversation=? AND ended_at IS NULL",
        (when, conversation),
    )
    conn.commit()


def wait(conn: sqlite3.Connection, conversation: str, detail: str) -> None:
    """The session shows a prompt that only a person answers. ``detail`` names it."""
    if _open(conn, conversation) is None:
        seen(conn, conversation, 0)
    turn(conn, conversation, "wait")
    conn.execute(
        "UPDATE life_sessions SET waits_for=?, waits_since=?, told_at=NULL "
        "WHERE conversation=? AND ended_at IS NULL",
        (detail, time.time(), conversation),
    )
    conn.commit()


def waits_for(conn: sqlite3.Connection, conversation: str) -> str:
    """The prompt the session waits at, or ``""``."""
    row = conn.execute(
        "SELECT waits_for FROM life_sessions WHERE conversation=? AND ended_at IS NULL",
        (conversation,),
    ).fetchone()
    return row["waits_for"] if row else ""


def told(conn: sqlite3.Connection, conversation: str, when: float) -> None:
    """Someone was told about the prompt, so it is not reported again."""
    conn.execute(
        "UPDATE life_sessions SET told_at=? WHERE conversation=? AND ended_at IS NULL",
        (when, conversation),
    )
    conn.commit()


def set_role(conn: sqlite3.Connection, conversation: str, role: str | None) -> None:
    """Put the role on the open session, or take it off. Nothing when there is no session."""
    put_role(conn, conversation, role)
    conn.commit()


def import_in_use(conn: sqlite3.Connection) -> None:
    """Copy the ``in_use`` list of an older cabildo, so its sessions are still resumed."""
    conn.execute(
        "INSERT OR IGNORE INTO conversations (conversation, do_not_resume) "
        "SELECT session_id, ended FROM in_use"
    )
    conn.execute(
        "INSERT INTO life_sessions (conversation, state, pid, started_at, ended_at) "
        "SELECT session_id, 'ended', pid, seen_at, seen_at FROM in_use "
        "WHERE session_id NOT IN (SELECT conversation FROM life_sessions)"
    )


def exited(
    conn: sqlite3.Connection,
    conversation: str,
    pid: int,
    *,
    clean: bool = False,
    lost: bool = False,
) -> bool:
    """Process ``pid`` of a conversation exited. Returns whether no other process runs it.

    The session ends only then. ``pid`` 0 means the process is unknown: with a recorded
    process still running, nothing ends.

    How it ends (LIFE-3): on purpose when ``clean`` (``SessionEnd`` ran, or the process
    switched) or the conversation has ``do_not_resume``; else ``lost`` when nobody saw the
    exit, ``start_failed`` when no hook ever ran, and ``crashed`` otherwise.
    """
    if _open(conn, conversation) is None:
        return True
    known = conn.execute(
        "SELECT pid, start FROM life_processes WHERE conversation=?", (conversation,)
    ).fetchall()
    live = [r["pid"] for r in known if r["pid"] != pid and _same(r["pid"], r["start"])]
    if live:
        for r in known:
            if r["pid"] not in live:
                _drop(conn, conversation, r["pid"])
        return False
    for r in known[1:]:  # all gone: leave until one is left, then end
        _drop(conn, conversation, r["pid"])
    apply(conn, conversation, _how(conn, conversation, clean=clean, lost=lost))
    return True


def _how(conn: sqlite3.Connection, conversation: str, *, clean: bool, lost: bool) -> str:
    """The action that ends the open session of a conversation."""
    if clean or do_not_resume(conn, conversation):
        return "end"
    if lost:
        return "lose"
    row = _open(conn, conversation)
    return "fail_start" if row is not None and row["state"] == "starting" else "crash"


def reconcile(conn: sqlite3.Connection, *, lost: bool) -> list[str]:
    """End every open session whose process is gone, and return their conversations.

    The daemon runs it with ``lost`` when it starts, before anything resumes: what it finds
    then ended while nobody watched, as in a power loss. Later passes record a crash.
    """
    gone = [
        row["conversation"]
        for row in conn.execute(
            "SELECT conversation, state, pid, started_at FROM life_sessions WHERE ended_at IS NULL"
        ).fetchall()
        if _gone(conn, row)
    ]
    for conversation in gone:
        exited(conn, conversation, 0, lost=lost)
        bus = store.get_session(conn, conversation)
        if bus is not None and bus["status"] == "active":
            store.end_session(conn, conversation)
    return gone


def _gone(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """Whether no process runs an open session. False when cabildo cannot tell."""
    conversation = row["conversation"]
    if procs.resumes(conversation):
        return False
    known = conn.execute(
        "SELECT pid, start FROM life_processes WHERE conversation=?", (conversation,)
    ).fetchall()
    if known:
        return not any(_same(r["pid"], r["start"]) for r in known)
    bus = store.get_session(conn, conversation)
    claude = bus is None or (bus["client"] or "claude") == "claude"
    if row["pid"]:
        pid = int(row["pid"])
        return not (_claude(pid) if claude else restart._alive(pid))
    if row["state"] == "starting":
        return time.time() - row["started_at"] >= STARTING_GRACE
    if bus is None:
        return False
    pid = int(bus["owner_pid"] or bus["claude_pid"] or 0)
    return not restart._alive(pid) if pid else bus["status"] == "ended"


def end_process(conn: sqlite3.Connection, pid: int, conversation: str = "") -> None:
    """A process exited: take it off each session it ran, and off that of ``conversation``."""
    found = [
        r["conversation"]
        for r in conn.execute(
            "SELECT conversation FROM life_sessions WHERE ended_at IS NULL AND pid=? AND pid>0 "
            "UNION SELECT conversation FROM life_processes WHERE pid=?",
            (pid, pid),
        )
    ]
    for each in dict.fromkeys([*found, conversation]):
        if each:
            exited(conn, each, pid)


def stop_resuming(conn: sqlite3.Connection, conversation: str) -> None:
    """A person, or the agent itself, ended the conversation: cabildo does not resume it."""
    apply(conn, conversation, "stop_resuming")


def do_not_resume(conn: sqlite3.Connection, conversation: str) -> bool:
    """Whether cabildo must not resume the conversation by itself."""
    row = conn.execute(
        "SELECT do_not_resume FROM conversations WHERE conversation=?", (conversation,)
    ).fetchone()
    return bool(row is not None and row["do_not_resume"])


def put_agent(
    conn: sqlite3.Connection, conversation: str, creator: str, *, keep: bool, deleted: bool
) -> None:
    """Write the place of a conversation in the creation tree, inside the caller's transaction.
    Only ``creation_store`` calls it.
    """
    conn.execute(
        "INSERT INTO conversations (conversation, do_not_resume, creator, keep, deleted_at) "
        "VALUES (?,0,?,?,?) ON CONFLICT (conversation) DO UPDATE SET creator=excluded.creator, "
        "keep=excluded.keep, deleted_at=COALESCE(deleted_at, excluded.deleted_at)",
        (conversation, creator, keep, time.time() if deleted else None),
    )


def drop_unstarted(conn: sqlite3.Connection, conversation: str) -> None:
    """Forget a conversation that never had a session: its start failed."""
    conn.execute(
        "DELETE FROM conversations WHERE conversation=? "
        "AND conversation NOT IN (SELECT conversation FROM life_sessions)",
        (conversation,),
    )
    conn.commit()


def import_spawns(conn: sqlite3.Connection) -> None:
    """Take the creators that an older cabildo wrote in ``spawns``, when the column is new."""
    conn.execute(
        "INSERT INTO conversations (conversation, do_not_resume, creator, keep) "
        "SELECT session_id, 0, parent_session, 1 FROM spawns WHERE session_id IS NOT NULL "
        "AND parent_session NOT IN ('', session_id) AND parent_session NOT LIKE 'human%' "
        "ON CONFLICT (conversation) DO UPDATE SET creator=excluded.creator, keep=1"
    )


def resumed_by(command: tuple[str, ...]) -> str:
    """The conversation a command continues, ``""`` for one that starts a new one."""
    if "--fork-session" in command:
        return ""
    for flag, value in pairwise(command):
        if flag == "--resume" and not value.startswith("-"):
            return value
    return ""
