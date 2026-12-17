"""``roles_poke``: wake a quiet holder of a role with a digest of what waits for it.

A role sets ``poke = "6h"`` in ``[roles.<name>]``. Each daemon pass, for a session that holds the
role and has been quiet for that long, the daemon computes a digest from the bus: messages it has
not read, open questions for the role, claims it has held for hours, and intents of its own that
have not finished. When the digest has a line, the daemon sends it as a direct message, which
wakes an idle session. When the digest is empty, nothing is sent.

A wake after an hour of quiet costs the holder a cold turn (the whole context is written to the
cache again), so the limits are strict: a role with ``poke`` is poked at most once per interval,
at least every hour (every 4 hours when the holder runs ``opus``), never while the load average is over the number of cores or the CPU throttles for
heat, and never in a ``[health] protected`` window.

State is read from the messages table: the last poke of a session is the newest direct message
from the daemon that starts with ``POKE_MARK``. A restart of the daemon does not poke again.
"""

from __future__ import annotations

import datetime as dt
import os
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import cloud, config, health, metrics, questions, store

POKE_MARK = "⏰ role poke"
MIN_INTERVAL = 3600.0  # seconds
MIN_INTERVAL_OPUS = 4 * 3600.0
UNREAD_AFTER = 300.0  # an unread message younger than this may still be on its way to a turn
CLAIM_AFTER = 6 * 3600.0
INTENT_AFTER = 3600.0
DAEMON_SESSION = "daemon"
DAEMON_HANDLE = "daemon"


@dataclass(frozen=True)
class Digest:
    """What waits for one holder of a role."""

    role: str
    unread: int = 0
    questions: int = 0
    claims: int = 0
    intents: int = 0
    asks: tuple[config.Ask, ...] = ()

    @property
    def empty(self) -> bool:
        """Whether nothing waits, so no poke is sent."""
        return not (self.unread or self.questions or self.claims or self.intents)

    @property
    def text(self) -> str:
        """The message: the mark, then one line for each thing that waits."""
        from . import roles as _roles

        lines = [f"{POKE_MARK}: {self.role}. This is what waits for you:"]
        if self.unread:
            lines.append(f"- {self.unread} unread message(s): call `inbox`.")
        if self.questions:
            lines.append(f"- {self.questions} open question(s) for the role: call `questions`.")
        if self.claims:
            lines.append(f"- {self.claims} claim(s) you hold for hours: release what you finished.")
        if self.intents:
            lines.append(f"- {self.intents} request(s) of yours still pending: call `intents`.")
        lines.append("Act on what is yours. If none of it is, do nothing and say nothing.")
        if self.asks:
            dummy = config.Role(self.role, asks=self.asks)
            block = _roles.ask_block(dummy)
            if block:
                lines.append(block)
        return "\n".join(lines)


def digest(
    conn: sqlite3.Connection,
    session_id: str,
    role: str,
    project: str,
    now: float,
    *,
    with_questions: bool = True,
    asks: tuple[config.Ask, ...] = (),
) -> Digest:
    """The digest for a holder: what waits for ``session_id`` as ``role`` of ``project``."""
    unread = [
        m
        for m in store.inbox(conn, session_id, unread_only=True, limit=200)
        if m["created_at"] <= now - UNREAD_AFTER
        and not m["to_role"]  # a question for the role is counted as one
        and not str(m["body"]).startswith(POKE_MARK)
    ]
    held = conn.execute(
        "SELECT COUNT(*) AS n FROM claims WHERE holder_session=? AND expires_at>? "
        "AND acquired_at<=?",
        (session_id, now, now - CLAIM_AFTER),
    ).fetchone()["n"]
    waiting = conn.execute(
        "SELECT COUNT(*) AS n FROM intents WHERE from_session=? "
        "AND status IN ('pending','running') AND created_at<=?",
        (session_id, now - INTENT_AFTER),
    ).fetchone()["n"]
    asked = (
        len(
            [
                q
                for q in questions.open_for_role(conn, role, store.role_key(project))
                if q.asked_by != session_id
            ]
        )
        if with_questions
        else 0
    )
    return Digest(role, len(unread), asked, int(held), int(waiting), asks)


def last_poke(conn: sqlite3.Connection, session_id: str) -> float:
    """The time of the newest poke of a session (0.0 for none)."""
    rows = conn.execute(
        "SELECT created_at FROM messages WHERE from_session=? AND to_session=? "
        "AND body LIKE ? ORDER BY created_at DESC",
        (DAEMON_SESSION, session_id, POKE_MARK + "%"),
    ).fetchall()
    return rows[0]["created_at"] if rows else 0.0


def interval_for(poke: float, model: str) -> float:
    """The interval to use, for a configured ``poke`` and the holder's model."""
    if "opus" in model.lower():
        return max(poke, MIN_INTERVAL_OPUS)
    return max(poke, MIN_INTERVAL)


def alive(row: sqlite3.Row) -> bool:
    """Whether the Claude of a session still runs (its process exists)."""
    pid = row["claude_pid"]
    return bool(pid) and Path(f"/proc/{int(pid)}").exists()


def quiet_holders(
    conn: sqlite3.Connection, role: str, project: str, group: str = ""
) -> list[sqlite3.Row]:
    """Sessions of ``project`` that hold ``role``, run, and are not ended; newest first.

    ``group`` (``Role.group``) adds the sessions of other projects below that folder that take the
    role from the same config file.

    ``store.role_holders`` counts only sessions seen in the last half hour, so it does not
    return a holder that has been quiet for hours. This does.
    """
    key, name = store.role_key(role), store.role_key(project)
    out: list[sqlite3.Row] = []
    for r in conn.execute(
        "SELECT * FROM sessions WHERE status='active' ORDER BY last_seen_at DESC"
    ):
        if store.role_key(r["project_name"] or "") != name and not store.in_group(r, group, key):
            continue
        if str(r["client"] or "").startswith(store.REMOTE_PREFIX) or not alive(r):
            continue
        if key in store.held_roles(conn, r["session_id"]):
            out.append(r)
    return out


def protected(now: float) -> bool:
    """Whether ``now`` is inside a ``[health] protected`` window."""
    return health.in_protected_window(health.settings().windows, dt.datetime.fromtimestamp(now))


def throttling(conn: sqlite3.Connection) -> bool:
    """Whether the CPU throttles for heat now (the ``thermal`` condition)."""
    return any(c.get("key") == "thermal" for c in store.active_conditions(conn))


class Supervisor:
    """The daemon's pass over the roles that set ``poke``. ``tick`` never raises."""

    def __init__(
        self,
        log: Callable[[str], None],
        load: Callable[[], float] = lambda: os.getloadavg()[0],
        cores: int = os.cpu_count() or 1,
    ) -> None:
        self._log = log
        self._load = load
        self._cores = cores
        self.error = ""  # what the last pass raised, "" when it ran clean (read by roles_watch)

    def tick(self, now: float | None = None) -> int:
        """Send the pokes that are due, and return how many were sent."""
        when = time.time() if now is None else now
        self.error = ""
        try:
            if self._load() > self._cores or protected(when):
                return 0
            conn = store.connect()
            try:
                if throttling(conn):
                    return 0
                sent = 0
                for project, entry in sorted(cloud.project_registry().items()):
                    sent += self._project(conn, project, entry.get("roots") or [], when)
                return sent
            finally:
                conn.close()
        except Exception as exc:  # a bad project must not stop the daemon
            self.error = f"{type(exc).__name__}: {exc}"
            self._log(f"roles poke: {self.error}")
            return 0

    def _project(self, conn: sqlite3.Connection, project: str, roots: list[str], now: float) -> int:
        cwd = next((r for r in roots if Path(r).is_dir()), "")
        if not cwd:
            return 0
        sent = 0
        for name, spec in config.role_specs(cwd, project).items():
            if spec.poke <= 0 or spec.inherited:  # the project that writes the role pokes it
                continue
            keys = [
                name,
                *(store.role_instances(conn, name, project, spec.group) if spec.per else []),
            ]
            for key in keys:
                for i, row in enumerate(quiet_holders(conn, key, project, spec.group)):
                    sent += self._poke(
                        conn, row, key, project, spec.poke, now, first=i == 0, asks=spec.asks
                    )
        return sent

    def _poke(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        role: str,
        project: str,
        poke: float,
        now: float,
        *,
        first: bool,
        asks: tuple[config.Ask, ...] = (),
    ) -> int:
        sid = row["session_id"]
        every = interval_for(poke, row["model"] or "")
        last = last_poke(conn, sid)
        if now - row["last_seen_at"] < every or now - last < every:
            return 0
        found = digest(conn, sid, role, project, now, with_questions=first, asks=asks)
        if found.empty:
            return 0
        store.post_message(
            conn,
            from_session=DAEMON_SESSION,
            from_handle=DAEMON_HANDLE,
            body=found.text,
            to_session=sid,
            project=row["project"],
            created_at=now,  # ``last_poke`` is compared with the time of a pass
        )
        metrics.event("role_poke", role, session_id=sid, project=project)
        self._log(f"roles poke: {project}/{role} -> {store.display_name(row, sid)}")
        return 1
