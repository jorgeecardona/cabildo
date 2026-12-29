"""Daemon tick: stop Claude sessions idle longer than stop_idle_hours.

Called every few minutes from the daemon. Sends SIGTERM to sessions whose
``last_seen_at`` is older than ``stop_idle_hours`` and that have no keeps
(no role, active claim, or schedule).

``kill`` is injectable for tests; in production it is ``os.kill``.
"""

from __future__ import annotations

import logging
import os
import signal
import time
from collections.abc import Callable

from . import config, crons, in_use, store

_log = logging.getLogger(__name__)


def _has_keeps(conn, session_id: str) -> bool:
    """Whether session_id has any keeps: role, active claim, or schedule.

    Returns True when any keep is found, or when the store is unreadable.
    """
    try:
        if store.held_roles(conn, session_id):
            return True
        now = time.time()
        row = conn.execute(
            "SELECT 1 FROM claims WHERE holder_session=? AND expires_at>? LIMIT 1",
            (session_id, now),
        ).fetchone()
        if row:
            return True
        return bool(crons.list_jobs(conn, session_id))
    except Exception:
        return True  # unreadable: treat as keeping


def tick(
    log: logging.Logger = _log,
    *,
    kill: Callable[[int, int], None] = os.kill,
) -> None:
    """Stop sessions idle longer than stop_idle_hours that have no keeps.

    Does nothing if stop_idle_hours is 0 (disabled).
    """
    hours = config.stop_idle_hours()
    if not hours:
        return

    cutoff = time.time() - hours * 3600
    # Wide window: find sessions that stopped heartbeating long ago.
    window = hours * 3600 + 86400.0

    try:
        conn = store.connect()
        try:
            rows = store.active_sessions(conn, window=window)
            for row in rows:
                pid = int(row["claude_pid"] or 0)
                if pid <= 0:
                    continue
                if float(row["last_seen_at"]) >= cutoff:
                    continue  # not idle long enough
                session_id = row["session_id"]
                if _has_keeps(conn, session_id):
                    continue
                log.info("idle-stop: sending SIGTERM to %s (pid %d)", session_id[:8], pid)
                in_use.forget(conn, session_id)
                try:
                    kill(pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    pass
        finally:
            conn.close()
    except Exception:
        log.exception("idle-stop tick failed")
