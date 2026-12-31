"""What the daemon's background jobs write in its log, so a working job differs from a dead one.

Each job writes one summary line per hour, and a line that repeats is written once per hour.
``Supervisor`` classes use ``Hourly``. ``Report`` writes the lines of the two jobs that have no
class of their own: the intent queue (pushes) and the hooks, whose errors are otherwise seen only
in transcripts. It reads what the bus and the metrics file already record (REL-15).
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable

from . import metrics, store

EVERY = 3600.0  # seconds


class Hourly:
    """Says whether a line with this key may be written: at most once per ``EVERY``."""

    def __init__(self) -> None:
        self._at: dict[str, float] = {}

    def due(self, key: str, now: float) -> bool:
        """True, and the time is kept, when ``key`` was not written in the last hour."""
        if key in self._at and now - self._at[key] < EVERY:
            return False
        self._at = {k: at for k, at in self._at.items() if now - at < EVERY}
        self._at[key] = now
        return True


class Report:
    """The hourly lines of the intent queue and of hook errors. ``tick`` never raises."""

    def __init__(self, log: Callable[[str], None], now: float | None = None) -> None:
        self._log = log
        self._hourly = Hourly()
        self._since = time.time() if now is None else now  # hook errors after this are not seen

    def tick(self, now: float | None = None) -> None:
        """Write the lines when an hour passed since the last ones."""
        when = time.time() if now is None else now
        if not self._hourly.due("report", when):
            return
        for job in (self._queue, self._hooks):
            try:
                job(when)
            except Exception as exc:  # a broken report must not stop the daemon
                self._log(f"job report: {type(exc).__name__}: {exc}")

    def _queue(self, now: float) -> None:
        conn = store.connect()
        try:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM intents WHERE finished_at>? "
                "OR status IN ('pending','running') GROUP BY status ORDER BY status",
                (now - EVERY,),
            ).fetchall()
        finally:
            conn.close()
        counts = ", ".join(f"{r['n']} {r['status']}" for r in rows) or "nothing"
        self._log(f"queue: {counts} (finished in the last hour, or waiting now)")

    def _hooks(self, now: float) -> None:
        conn = metrics.connect()
        try:
            rows = conn.execute(
                "SELECT name, detail FROM events WHERE kind IN (?,?) AND at>? AND at<=?",
                (metrics.HOOK_ERROR, metrics.FAIL_CLOSED, self._since, now),
            ).fetchall()
        finally:
            conn.close()
        self._since = now
        self._log(f"hooks: {len(rows)} error(s) since the last line")
        for (name, detail), n in Counter((r["name"], r["detail"]) for r in rows).most_common():
            self._log(f"hook error: {name}: {detail} ({n} time(s))")
