"""``roles_watch``: say when a role that must run has no session, or a daemon loop keeps failing.

Two conditions, raised through the bus like the memory one (``store.raise_condition``), so every
session reads them in its next prompt:

- ``role-down:<project>/<role>``: a role with ``keep`` has had no session for ``DOWN_AFTER``
  seconds. It turns critical after ``CRITICAL_AFTER``. It clears when a session holds the role.
  It is only checked while a workspace is open (``workspace``), and it never opens a desktop
  notification: a person who has not opened cabildo is not interrupted.
- ``daemon-loop:<name>``: the keep, poke or feeds pass raised on ``FAILS`` passes in a row. It
  clears on the first clean pass. A desktop notification tells you when this one starts.

The daemon starts a missing role every minute, so a role that stays missing means the start does
not work (the load, the limit of 3 starts an hour, an error) or the daemon itself is stuck.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Mapping
from typing import Protocol

from . import roles_keep, store

DOWN_AFTER = 600.0  # seconds without a session before the alert
CRITICAL_AFTER = 3600.0
FAILS = 3  # passes in a row that raise before the alert
SOURCE = "daemon:watch"


class Loop(Protocol):
    """A daemon pass that records what its last run raised."""

    error: str


class Watchdog:
    """Compares what ``keep`` wants with what runs, once a pass. ``tick`` never raises."""

    def __init__(
        self,
        log: Callable[[str], None],
        notify: Callable[[str, str], object] | None = None,
        workspace: Callable[[], bool] | None = None,
    ) -> None:
        self._log = log
        self._notify = notify
        self._workspace = workspace  # None: check the roles whether or not a workspace is open
        self._since: dict[tuple[str, str], float] = {}  # (project, role) -> first seen short
        self._fails: dict[str, int] = {}

    def tick(self, loops: Mapping[str, Loop], now: float | None = None) -> None:
        """Check the roles and the loops once."""
        when = time.time() if now is None else now
        try:
            conn = store.connect()
            try:
                self._roles(conn, when)
                self._loops(conn, loops)
            finally:
                conn.close()
        except Exception as exc:  # the watchdog must not stop the daemon
            self._log(f"roles watch: {type(exc).__name__}: {exc}")

    def _say(self, summary: str, body: str, *, popup: bool) -> None:
        self._log(f"⚠ {summary}")
        if popup and self._notify is not None:
            self._notify(summary, body)

    def _forget_roles(self, conn: sqlite3.Connection) -> None:
        """No workspace is open: drop the timers and the alerts of the roles."""
        self._since.clear()
        for cond in store.active_conditions(conn):
            if str(cond["key"]).startswith("role-down:"):
                store.clear_condition(
                    conn, key=cond["key"], headline="no workspace is open", source=SOURCE
                )

    def _roles(self, conn: sqlite3.Connection, now: float) -> None:
        if self._workspace is not None and not self._workspace():
            self._forget_roles(conn)
            return
        short: dict[tuple[str, str], int] = {}
        for project, roots in sorted(roles_keep.project_folders(conn).items()):
            for name, keep in roles_keep.short_roles(conn, project, roots):
                short[(project, name)] = keep
        for key in [k for k in self._since if k not in short]:
            project, name = key
            del self._since[key]
            store.clear_condition(
                conn,
                key=f"role-down:{project}/{name}",
                headline=f"{project}/{name} runs again",
                source=SOURCE,
            )
        for (project, name), keep in short.items():
            first = self._since.setdefault((project, name), now)
            if now - first < DOWN_AFTER:
                continue
            minutes = int((now - first) // 60)
            res = store.raise_condition(
                conn,
                key=f"role-down:{project}/{name}",
                level="crit" if now - first >= CRITICAL_AFTER else "warn",
                headline=f"{project}/{name} has had no session for {minutes} min (keep = {keep})",
                advice=(
                    "The daemon starts it every minute, unless the load is over the number of "
                    "cores, it started 3 times in the last hour, or the start fails: see "
                    "`journalctl --user -u cabildo-daemon` for the `roles keep` lines. Open it "
                    f"by hand: run `cabildo` in the {project} folder and take the role."
                ),
                source=SOURCE,
            )
            if res["announced"]:
                self._say(f"{project}/{name} is not running", res["headline"], popup=False)

    def _loops(self, conn: sqlite3.Connection, loops: Mapping[str, Loop]) -> None:
        for name, loop in loops.items():
            key = f"daemon-loop:{name}"
            if not loop.error:
                if self._fails.pop(name, 0) >= FAILS:
                    store.clear_condition(
                        conn,
                        key=key,
                        headline=f"the daemon's {name} pass runs again",
                        source=SOURCE,
                    )
                continue
            self._fails[name] = self._fails.get(name, 0) + 1
            if self._fails[name] < FAILS:
                continue
            res = store.raise_condition(
                conn,
                key=key,
                level="crit",
                headline=f"the daemon's {name} pass fails: {loop.error[:160]}",
                advice=(
                    "It has failed on every pass for "
                    f"{self._fails[name]} minutes. A schema error means the daemon runs older "
                    "code than the database: `cabildo service reload`. Else read "
                    "`journalctl --user -u cabildo-daemon`."
                ),
                source=SOURCE,
            )
            if res["announced"]:
                self._say(f"the daemon's {name} pass fails", res["headline"], popup=True)
