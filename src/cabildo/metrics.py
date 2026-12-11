"""Hook cost telemetry, kept in its own file ``metrics.db`` next to the bus database.

One row per hook fire. The bus database holds the locks the guard reads, and every hook call
used to add a row to it (900,000 rows in five months). A separate file keeps those writes away
from the guard's single writer, and a 30-day retention keeps the file small.

Writes are best effort: a failure here never reaches a session.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

from . import store

RETENTION_DAYS = 30
SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS hook_metrics (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    at             REAL NOT NULL,
    session_id     TEXT,
    event          TEXT NOT NULL,
    injected_chars INTEGER NOT NULL DEFAULT 0,
    elapsed_ms     REAL
);
CREATE INDEX IF NOT EXISTS idx_hook_metrics_at ON hook_metrics(at);
CREATE INDEX IF NOT EXISTS idx_hook_metrics_session ON hook_metrics(session_id);
"""


def db_path() -> Path:
    """The metrics file, next to the bus database."""
    return store.db_path().with_name("metrics.db")


def connect() -> sqlite3.Connection:
    """Open the metrics file in WAL mode, creating it when it is new."""
    p = db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=2000")
    conn.execute("PRAGMA journal_mode=WAL")
    if conn.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
        conn.executescript(_SCHEMA)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()
    return conn


def record(
    conn: sqlite3.Connection,
    *,
    session_id: str | None,
    event: str,
    injected_chars: int,
    elapsed_ms: float | None,
    at: float | None = None,
) -> None:
    """Append one row for a hook fire. ``injected_chars`` is the context the hook pushed into
    the model (0 when silent). ``elapsed_ms`` is the hook's wall time.
    """
    conn.execute(
        "INSERT INTO hook_metrics(at, session_id, event, injected_chars, elapsed_ms) "
        "VALUES (?,?,?,?,?)",
        (time.time() if at is None else at, session_id, event, int(injected_chars), elapsed_ms),
    )
    conn.commit()


def count(conn: sqlite3.Connection, event: str, since: float) -> int:
    """How many times ``event`` fired since a timestamp."""
    row = conn.execute(
        "SELECT COUNT(*) FROM hook_metrics WHERE event = ? AND at >= ?", (event, since)
    ).fetchone()
    return int(row[0])


def _p95(conn: sqlite3.Connection, where: str, args: list[Any]) -> float | None:
    """The 95th percentile of ``elapsed_ms`` over the rows ``where`` selects."""
    n = conn.execute(
        f"SELECT COUNT(elapsed_ms) FROM hook_metrics WHERE {where} AND elapsed_ms IS NOT NULL",
        args,
    ).fetchone()[0]
    if not n:
        return None
    row = conn.execute(
        f"SELECT elapsed_ms FROM hook_metrics WHERE {where} AND elapsed_ms IS NOT NULL "
        "ORDER BY elapsed_ms LIMIT 1 OFFSET ?",
        [*args, int((n - 1) * 0.95)],
    ).fetchone()
    return float(row[0])


def summary(
    conn: sqlite3.Connection,
    *,
    since: float | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Totals and a per-event breakdown, since a timestamp and for one session if given.

    Each event also carries ``p95_ms``, the 95th percentile of its wall time.
    """
    where = "1=1"
    args: list[Any] = []
    if since is not None:
        where += " AND at >= ?"
        args.append(since)
    if session_id is not None:
        where += " AND session_id = ?"
        args.append(session_id)
    per_event = [
        dict(r)
        for r in conn.execute(
            "SELECT event, COUNT(*) AS fires, COALESCE(SUM(injected_chars),0) AS chars, "
            "COALESCE(SUM(CASE WHEN injected_chars>0 THEN 1 ELSE 0 END),0) AS injections, "
            "AVG(elapsed_ms) AS avg_ms, COALESCE(SUM(elapsed_ms),0) AS total_ms "
            f"FROM hook_metrics WHERE {where} GROUP BY event ORDER BY chars DESC",
            args,
        )
    ]
    for e in per_event:
        e["p95_ms"] = _p95(conn, f"{where} AND event = ?", [*args, e["event"]])
    total = conn.execute(
        "SELECT COUNT(*) AS fires, COALESCE(SUM(injected_chars),0) AS chars, "
        "COALESCE(SUM(elapsed_ms),0) AS total_ms, "
        "COUNT(DISTINCT session_id) AS sessions, MIN(at) AS first_at, MAX(at) AS last_at "
        f"FROM hook_metrics WHERE {where}",
        args,
    ).fetchone()
    return {"total": dict(total), "per_event": per_event}


def prune(conn: sqlite3.Connection, now: float, days: int = RETENTION_DAYS) -> int:
    """Delete rows older than ``days``, then shrink the write-ahead log. Returns the rows deleted."""
    cur = conn.execute("DELETE FROM hook_metrics WHERE at < ?", (now - days * 86400,))
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return cur.rowcount


def adopt(
    bus: sqlite3.Connection, conn: sqlite3.Connection, now: float, days: int = RETENTION_DAYS
) -> int:
    """Move the rows of the old ``hook_metrics`` table of the bus database into this file.

    Only the last ``days`` come across. The old table is then dropped, which frees its pages
    inside the bus file. Returns the rows copied; 0 when the old table is gone or empty. A bus
    file read by an older cabildo gets an empty table again; that is not moved.
    """
    if bus.execute("SELECT 1 FROM hook_metrics LIMIT 1").fetchone() is None:
        return 0
    cutoff = now - days * 86400
    copied = 0
    cur = bus.execute(
        "SELECT at, session_id, event, injected_chars, elapsed_ms FROM hook_metrics "
        "WHERE at >= ? ORDER BY at",
        (cutoff,),
    )
    while batch := cur.fetchmany(5000):
        conn.executemany(
            "INSERT INTO hook_metrics(at, session_id, event, injected_chars, elapsed_ms) "
            "VALUES (?,?,?,?,?)",
            [tuple(r) for r in batch],
        )
        conn.commit()
        copied += len(batch)
    bus.execute("DROP TABLE hook_metrics")
    bus.commit()
    return copied


def tick(now: float) -> None:
    """The daemon's hourly pass: adopt the old table once, prune, and shrink the log.

    It opens its own connections, so the daemon can run it on a thread. The first pass on a
    large bus file takes several seconds.
    """
    bus = store.connect()
    conn = connect()
    try:
        try:
            adopt(bus, conn, now)
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
        prune(conn, now)
    finally:
        conn.close()
        bus.close()
