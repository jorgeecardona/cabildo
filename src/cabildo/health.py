"""Health: real time at the computer, protected time, and what agents did while you were away.

All of it is off until the machine-wide ``~/.cabildo/config.toml`` turns it on:

    [health]
    presence  = true                          # note once a minute whether you are there
    protected = ["weekends 14:00-24:00"]      # time you want to keep free of work
    remind    = false                         # one notification when protected time starts

Presence comes from the desktop: how long the keyboard and mouse have been idle, and whether the
screen is locked (GNOME on Linux). Only one bit per minute is stored, "there" or "away": no keys,
windows or screens. A minute with no note (computer asleep, daemon down) counts as away. The
reports also count a minute inside a block of your prompts as "there".
"""

from __future__ import annotations

import datetime as dt
import re
import sqlite3
import subprocess
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from . import config, desktop, hours

SAMPLE = 60.0  # seconds between two notes
IDLE_THERE = 60.0  # input within this many seconds means "there"
BREAK = 5  # minutes away that end a sitting
KEPT_UNDER = 15  # a protected day with fewer minutes of work than this was kept
_BUCKET = 300  # seconds: an agent that said anything in a bucket worked through it
_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_GROUPS = {"daily": range(7), "weekdays": range(5), "weekends": range(5, 7)}
_WINDOW = re.compile(r"^\s*([a-z,]+)\s+(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*$")
_IDLE = (
    "gdbus",
    "call",
    "--session",
    "--dest",
    "org.gnome.Mutter.IdleMonitor",
    "--object-path",
    "/org/gnome/Mutter/IdleMonitor/Core",
    "--method",
    "org.gnome.Mutter.IdleMonitor.GetIdletime",
)
_LOCKED = (
    "gdbus",
    "call",
    "--session",
    "--dest",
    "org.gnome.ScreenSaver",
    "--object-path",
    "/org/gnome/ScreenSaver",
    "--method",
    "org.gnome.ScreenSaver.GetActive",
)

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


@dataclass(frozen=True)
class Window:
    """Protected time: these weekdays (0 is Monday), from ``start`` to ``end`` minutes."""

    name: str
    days: frozenset[int]
    start: int
    end: int


@dataclass(frozen=True)
class Settings:
    """``[health]``. ``bad`` lists the ``protected`` entries that could not be read."""

    presence: bool = False
    remind: bool = False
    windows: tuple[Window, ...] = ()
    bad: tuple[str, ...] = ()


@dataclass(frozen=True)
class Sitting:
    """One day at the computer."""

    date: dt.date
    minutes: int
    longest: int  # minutes of the longest run with no BREAK away
    longest_from: int  # its first minute, as minutes since the epoch
    breaks: int


@dataclass(frozen=True)
class Protected:
    """The work done inside one protected window of one day."""

    date: dt.date
    window: str
    minutes: int

    @property
    def kept(self) -> bool:
        """True when the day's protected time stayed free."""
        return self.minutes < KEPT_UNDER


@dataclass(frozen=True)
class Away:
    """Agent work while the human was away, in minutes."""

    clock: int  # time during which at least one agent worked
    agents: int  # the same, counted once per agent


def parse_window(text: str) -> Window | None:
    """``"weekends 14:00-24:00"`` or ``"mon,wed 19:00-21:30"`` as a ``Window``, else None."""
    found = _WINDOW.match(text.lower())
    if not found:
        return None
    names, h1, m1, h2, m2 = found.groups()
    start, end = int(h1) * 60 + int(m1), int(h2) * 60 + int(m2)
    days: set[int] = set()
    for name in names.split(","):
        if name in _GROUPS:
            days.update(_GROUPS[name])
        elif name in _DAYS:
            days.add(_DAYS.index(name))
        else:
            return None
    if not (0 <= start < end <= 24 * 60) or int(m1) > 59 or int(m2) > 59:
        return None
    return Window(" ".join(text.lower().split()), frozenset(days), start, end)


def settings() -> Settings:
    """``[health]`` of the machine-wide config. A repo's config is never read."""
    table = config.health_table()
    entries = table.get("protected")
    entries = [e for e in entries if isinstance(e, str)] if isinstance(entries, list) else []
    parsed = [(e, parse_window(e)) for e in entries]
    return Settings(
        presence=table.get("presence") is True,
        remind=table.get("remind") is True,
        windows=tuple(w for _, w in parsed if w),
        bad=tuple(e for e, w in parsed if not w),
    )


def _answer(argv: Sequence[str], runner: Runner) -> str | None:
    try:
        done = runner(list(argv), capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout if done.returncode == 0 else None


def present_now(runner: Runner = subprocess.run) -> bool | None:
    """Whether the human is at the computer now, or None when the desktop cannot say."""
    idle = re.search(r"uint64 (\d+)", _answer(_IDLE, runner) or "")
    if not idle:
        return None
    if "true" in (_answer(_LOCKED, runner) or ""):
        return False
    return int(idle[1]) < IDLE_THERE * 1000


def note(conn: sqlite3.Connection, now: float, present: bool) -> None:
    """Keep one minute: there or away."""
    conn.execute(
        "INSERT INTO presence(minute, present) VALUES(?, ?) "
        "ON CONFLICT(minute) DO UPDATE SET present = max(present, excluded.present)",
        (int(now // 60), int(present)),
    )
    conn.commit()


def _window_at(windows: Iterable[Window], when: dt.datetime) -> Window | None:
    minute = when.hour * 60 + when.minute
    return next(
        (w for w in windows if when.weekday() in w.days and w.start <= minute < w.end), None
    )


def in_protected_window(windows: Iterable[Window], when: dt.datetime) -> bool:
    """Whether ``when`` falls inside one of the protected windows."""
    return _window_at(windows, when) is not None


def due_reminder(
    conn: sqlite3.Connection, windows: Sequence[Window], now: float, tz: dt.tzinfo | None = None
) -> Window | None:
    """The protected window to remind about now: once per window and day, then None."""
    when = dt.datetime.fromtimestamp(now, tz)
    window = _window_at(windows, when)
    if window is None:
        return None
    cur = conn.execute(
        "INSERT OR IGNORE INTO reminded(day, window) VALUES(?, ?)",
        (when.date().isoformat(), window.name),
    )
    conn.commit()
    return window if cur.rowcount else None


def tick(
    conn: sqlite3.Connection,
    now: float,
    *,
    config_now: Settings | None = None,
    runner: Runner = subprocess.run,
    notify: Callable[[str, str], object] = desktop.notify,
) -> None:
    """The daemon's minute: note presence, and remind when protected time starts."""
    current = config_now or settings()
    if not (current.presence or (current.remind and current.windows)):
        return
    present = present_now(runner)
    if present is None:
        return
    if current.presence:
        note(conn, now, present)
    if present and current.remind and (window := due_reminder(conn, current.windows, now)):
        notify("Protected time", f"{window.name} has started. cabildo only tells you once.")


# --------------------------------------------------------------------------- #
# Reports
# --------------------------------------------------------------------------- #
def present_minutes(conn: sqlite3.Connection, since: float) -> list[int]:
    """The minutes (since the epoch) noted as "there", oldest first."""
    return [
        r[0]
        for r in conn.execute(
            "SELECT minute FROM presence WHERE present=1 AND minute >= ? ORDER BY minute",
            (int(since // 60),),
        )
    ]


def sittings(minutes: Sequence[int], tz: dt.tzinfo | None = None) -> list[Sitting]:
    """One ``Sitting`` per working day of the minutes spent at the computer."""
    days: dict[dt.date, list[int]] = {}
    for m in minutes:
        days.setdefault(hours.day_of(m * 60, tz), []).append(m)
    out: list[Sitting] = []
    for date, mine in sorted(days.items()):
        runs: list[list[int]] = [[mine[0], mine[0]]]
        for m in mine[1:]:
            if m - runs[-1][1] - 1 < BREAK:
                runs[-1][1] = m
            else:
                runs.append([m, m])
        best = max(runs, key=lambda r: r[1] - r[0])
        out.append(Sitting(date, len(mine), best[1] - best[0] + 1, best[0], len(runs) - 1))
    return out


def worked_minutes(report: hours.Report, present: Iterable[int]) -> set[int]:
    """Every minute you were there: noted by the desktop, or inside a block of prompts."""
    out = set(present)
    for day in report.days:
        for block in day.blocks:
            out.update(range(int(block.start // 60), int(block.end // 60)))
    return out


def protected_days(
    windows: Sequence[Window],
    worked: set[int],
    dates: Sequence[dt.date],
    now: float,
    tz: dt.tzinfo | None = None,
) -> list[Protected]:
    """The work inside each protected window of ``dates`` that has started, oldest first."""
    out: list[Protected] = []
    for date in dates:
        midnight = dt.datetime.combine(date, dt.time(), tz)
        for w in windows:
            start = (midnight + dt.timedelta(minutes=w.start)).timestamp()
            end = (midnight + dt.timedelta(minutes=w.end)).timestamp()
            if date.weekday() not in w.days or start > now:
                continue
            inside = range(int(start // 60), int(min(end, now) // 60))
            out.append(Protected(date, w.name, sum(m in worked for m in inside)))
    return out


def agents_away(conn: sqlite3.Connection, since: float, worked: set[int]) -> Away:
    """Agent work in the five-minute slots when you were not there for a single minute."""
    slots: set[int] = set()
    per_agent: set[tuple[int, str, str]] = set()
    for r in conn.execute(
        "SELECT ts, session_id, COALESCE(agent_id,'') agent FROM usage_messages WHERE ts >= ?",
        (since,),
    ):
        slot = int(r["ts"] // _BUCKET)
        first = slot * _BUCKET // 60
        if any(m in worked for m in range(first, first + _BUCKET // 60)):
            continue
        slots.add(slot)
        per_agent.add((slot, r["session_id"], r["agent"]))
    minutes = _BUCKET // 60
    return Away(len(slots) * minutes, len(per_agent) * minutes)


@dataclass(frozen=True)
class Report:
    """The health numbers for the days of an hours report."""

    sittings: tuple[Sitting, ...]
    noted_since: float  # the first minute noted as "there", 0 when there is none
    protected: tuple[Protected, ...]
    away: Away
    bad_windows: tuple[str, ...]


def collect(
    conn: sqlite3.Connection,
    base: hours.Report,
    now: float,
    current: Settings | None = None,
    tz: dt.tzinfo | None = None,
) -> Report:
    """The health report that goes with ``base``."""
    current = current or settings()
    first = base.days[0].date
    since = dt.datetime.combine(first, dt.time(hours.DAY_STARTS), tz).timestamp()
    present = present_minutes(conn, since)
    worked = worked_minutes(base, present)
    oldest = conn.execute("SELECT min(minute) FROM presence WHERE present=1").fetchone()[0]
    return Report(
        sittings=tuple(sittings(present, tz)),
        noted_since=(oldest or 0) * 60.0,
        protected=tuple(
            protected_days(current.windows, worked, [d.date for d in base.days], now, tz)
        ),
        away=agents_away(conn, since, worked),
        bad_windows=current.bad,
    )


def text(report: Report, tz: dt.tzinfo | None = None) -> str:
    """The report as plain text, to follow the hours."""
    lines: list[str] = []
    if report.sittings:
        since = dt.datetime.fromtimestamp(report.noted_since, tz)
        lines += [
            "",
            f"At the computer (keyboard and mouse, noted since {since:%a %m-%d %H:%M}):",
            "day         at computer  longest sitting     breaks",
        ]
        for s in report.sittings:
            began = dt.datetime.fromtimestamp(s.longest_from * 60, tz)
            lines.append(
                f"{s.date:%a %m-%d}   {s.minutes / 60:>9.1f} h  "
                f"{s.longest / 60:>5.1f} h from {began:%H:%M}  {s.breaks:>6}"
            )
    for name in sorted({p.window for p in report.protected}):
        mine = [p for p in report.protected if p.window == name]
        inside = sum(p.minutes for p in mine)
        recent = ", ".join(f"{p.date:%a %m-%d} {p.minutes / 60:.1f} h" for p in mine[-4:])
        lines += [
            "",
            f"Protected time, {name}: kept {sum(p.kept for p in mine)} of {len(mine)} days, "
            f"{inside / 60:.1f} h of work inside.",
            f"  Work inside on the last days: {recent}.",
        ]
    if report.bad_windows:
        lines.append(f"Cannot read [health] protected: {', '.join(report.bad_windows)}")
    if report.away.clock:
        lines += [
            "",
            f"While you were away, agents worked {report.away.clock / 60:.1f} h of clock time "
            f"({report.away.agents / 60:.1f} agent-hours).",
        ]
    return "\n".join(lines)
