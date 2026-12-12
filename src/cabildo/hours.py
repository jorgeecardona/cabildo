"""``cabildo hours``: how long, when and on what you work, counted from the prompts you type.

The signal is the time of each prompt a person typed in a Claude Code session (the transcripts the
daemon already reads). Prompts that a program sent are left out: the push plugin, loops and
crons, compaction summaries, sessions an agent started, and any long text that repeats.

Reading and thinking leave no mark, so the numbers are what the prompts show, not a stopwatch:

- A **block** is a run of prompts with no gap over ``GAP``. It lasts from its first prompt to its
  last, plus ``TAIL`` for the last one.
- The time between two prompts of a block belongs to the project of the first.
- A **stretch** is a run of prompts with no gap over ``PAUSE``: how long you went on without a
  pause of that length between prompts.
- A day starts at ``DAY_STARTS`` o'clock, so work after midnight belongs to the evening before.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

GAP = 30 * 60.0  # a longer silence ends a block
TAIL = 5 * 60.0  # counted after the last prompt of a block
PAUSE = 10 * 60.0  # a longer silence ends a stretch
DAY_STARTS = 4  # hour of the day on which a new day begins
LATE = 21  # hour after which work counts as late
KEEP_DAYS = 400.0
_REPEAT_MIN_CHARS = 40
_REPEAT_TIMES = 3
_PREFIX = 60
_AUTOMATED = (
    "The cabildo-push plugin",
    "This session is being continued",
    "Loop check",
    "Loop tick",
    "Fast tick",
    "Every-",
    "<",
    "[SYSTEM",
    "[Request interrupted",
    "Caveat:",
    "Base directory for this skill",
)
_BARS = "▁▂▃▄▅▆▇█"
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


@dataclass(frozen=True)
class Prompt:
    """One prompt a person typed."""

    ts: float
    project: str
    session_id: str
    body: str = ""  # what was typed; empty when the caller only needs the time


@dataclass(frozen=True)
class Block:
    """A run of prompts with no long gap. ``seconds`` is its time, by project."""

    start: float
    end: float  # the last prompt plus TAIL
    prompts: int
    seconds: Mapping[str, float]

    @property
    def length(self) -> float:
        """Seconds from the first prompt to ``end``."""
        return self.end - self.start


@dataclass(frozen=True)
class Day:
    """One working day, from ``DAY_STARTS`` o'clock to the next."""

    date: dt.date
    blocks: tuple[Block, ...]
    longest_stretch: float  # seconds
    stretch_at: float  # when the longest stretch began, 0 when there is none

    @property
    def first(self) -> float:
        """When the first prompt came, 0 on a day without work."""
        return self.blocks[0].start if self.blocks else 0.0

    @property
    def last(self) -> float:
        """The end of the last block, 0 on a day without work."""
        return self.blocks[-1].end if self.blocks else 0.0

    @property
    def active(self) -> float:
        """Seconds of work."""
        return sum(b.length for b in self.blocks)

    @property
    def prompts(self) -> int:
        """Prompts of the day."""
        return sum(b.prompts for b in self.blocks)

    @property
    def by_project(self) -> Mapping[str, float]:
        """Seconds of work by project."""
        total: defaultdict[str, float] = defaultdict(float)
        for b in self.blocks:
            for name, seconds in b.seconds.items():
                total[name] += seconds
        return dict(total)


@dataclass(frozen=True)
class Report:
    """Every day of the window, oldest first, and what they add up to."""

    days: tuple[Day, ...]
    since: float  # the first prompt that is counted, 0 when there is none
    hours_of_day: tuple[int, ...]  # prompts by hour, 24 values
    now_stretch: float  # seconds of the stretch that is going on, 0 when you paused
    now_started: float


def is_automated(text: str) -> bool:
    """True when a program, not a person, sent ``text``."""
    return text.startswith(_AUTOMATED)


def human_prompts(conn: sqlite3.Connection, since: float) -> list[Prompt]:
    """The prompts a person typed since ``since``, oldest first.

    Left out: text a program sends (``is_automated``), sessions an agent started, and a text of
    ``_REPEAT_MIN_CHARS`` or more that starts the same way ``_REPEAT_TIMES`` times or more, which
    a loop or a script sends and a person does not type.
    """
    spawned = {
        r[0] for r in conn.execute("SELECT session_id FROM spawns WHERE session_id IS NOT NULL")
    }
    rows = conn.execute(
        "SELECT session_id, ts, COALESCE(NULLIF(project_name,''),'(none)') project, body "
        "FROM transcript_messages WHERE role='user' AND ts >= ? ORDER BY ts",
        (since,),
    ).fetchall()
    repeats = Counter(
        " ".join(r["body"].split())[:_PREFIX] for r in rows if len(r["body"]) >= _REPEAT_MIN_CHARS
    )
    out: list[Prompt] = []
    for r in rows:
        text = r["body"].strip()
        key = " ".join(text.split())[:_PREFIX]
        if (
            r["session_id"] in spawned
            or is_automated(text)
            or (len(text) >= _REPEAT_MIN_CHARS and repeats[key] >= _REPEAT_TIMES)
        ):
            continue
        out.append(Prompt(r["ts"], r["project"], r["session_id"], text))
    return out


def blocks(prompts: Sequence[Prompt], gap: float = GAP, tail: float = TAIL) -> list[Block]:
    """Group ``prompts`` (oldest first) into blocks, and share each block's time by project."""
    out: list[Block] = []
    run: list[Prompt] = []

    def close() -> None:
        if not run:
            return
        seconds: defaultdict[str, float] = defaultdict(float)
        for i, p in enumerate(run):
            seconds[p.project] += run[i + 1].ts - p.ts if i + 1 < len(run) else tail
        out.append(Block(run[0].ts, run[-1].ts + tail, len(run), dict(seconds)))
        run.clear()

    for p in prompts:
        if run and p.ts - run[-1].ts > gap:
            close()
        run.append(p)
    close()
    return out


def day_of(ts: float, tz: dt.tzinfo | None = None, starts: int = DAY_STARTS) -> dt.date:
    """The working day a moment belongs to."""
    return (dt.datetime.fromtimestamp(ts, tz) - dt.timedelta(hours=starts)).date()


def _stretch(prompts: Sequence[Prompt], pause: float) -> tuple[float, float, float]:
    """The longest run of prompts with no gap over ``pause``: seconds, its start, its end."""
    best = (0.0, 0.0, 0.0)
    start = prompts[0].ts if prompts else 0.0
    for i, p in enumerate(prompts):
        last = i + 1 == len(prompts) or prompts[i + 1].ts - p.ts > pause
        if last:
            if p.ts - start >= best[0]:
                best = (p.ts - start, start, p.ts)
            if i + 1 < len(prompts):
                start = prompts[i + 1].ts
    return best


def build(
    prompts: Sequence[Prompt],
    now: float,
    days: int,
    *,
    tz: dt.tzinfo | None = None,
    gap: float = GAP,
    pause: float = PAUSE,
) -> Report:
    """The report for the last ``days`` working days, today included."""
    today = day_of(now, tz)
    first_day = today - dt.timedelta(days=days - 1)
    kept = [p for p in prompts if day_of(p.ts, tz) >= first_day]
    by_day: dict[dt.date, list[Prompt]] = defaultdict(list)
    for p in kept:
        by_day[day_of(p.ts, tz)].append(p)
    made: list[Day] = []
    for n in range(days):
        date = first_day + dt.timedelta(days=n)
        todays = by_day.get(date, [])
        length, began, _ = _stretch(todays, pause)
        made.append(Day(date, tuple(blocks(todays, gap)), length, began))
    hours = [0] * 24
    for p in kept:
        hours[dt.datetime.fromtimestamp(p.ts, tz).hour] += 1
    length, began, ended = _stretch(by_day.get(today, []), pause)
    going = bool(by_day.get(today)) and now - ended <= pause
    return Report(
        tuple(made),
        kept[0].ts if kept else 0.0,
        tuple(hours),
        (now - began) if going else 0.0,
        began if going else 0.0,
    )


# --------------------------------------------------------------------------- #
# Text
# --------------------------------------------------------------------------- #
def _clock(ts: float, tz: dt.tzinfo | None) -> str:
    return dt.datetime.fromtimestamp(ts, tz).strftime("%H:%M") if ts else "  -  "


def _hours(seconds: float) -> str:
    return f"{seconds / 3600:.1f} h"


def _spark(values: Sequence[float]) -> str:
    top = max(values, default=0)
    if top <= 0:
        return " " * len(values)
    return "".join(
        _BARS[min(len(_BARS) - 1, int(v / top * (len(_BARS) - 1) + 0.5))] if v else " "
        for v in values
    )


def _share(seconds: Mapping[str, float], limit: int = 6) -> str:
    total = sum(seconds.values()) or 1.0
    top = sorted(seconds.items(), key=lambda kv: -kv[1])[:limit]
    return ", ".join(f"{name} {v / total:.0%}" for name, v in top)


def _day_start(day: Day, tz: dt.tzinfo | None) -> float:
    return dt.datetime.combine(day.date, dt.time(DAY_STARTS), tz).timestamp()


@dataclass(frozen=True)
class Totals:
    """What the days of a report add up to."""

    days_worked: int
    days: int
    active: float  # seconds
    average: float  # seconds on a day worked
    longest_day: Day
    latest_finish: Day  # the day whose last block ended latest after the day began
    earliest_start: Day
    late_share: float  # of the time, after LATE o'clock or before DAY_STARTS
    weekday_average: Mapping[str, float]  # seconds, by weekday name, zero days included
    projects: Mapping[str, float]  # seconds
    streak: int  # days in a row, counted back from today (or yesterday while today is empty)


def totals(report: Report, tz: dt.tzinfo | None = None) -> Totals | None:
    """The totals of ``report``, or None when it has no work."""
    worked = [d for d in report.days if d.blocks]
    if not worked:
        return None
    by_weekday: dict[int, list[float]] = defaultdict(list)
    for d in report.days:
        by_weekday[d.date.weekday()].append(d.active)
    project: defaultdict[str, float] = defaultdict(float)
    for d in worked:
        for name, seconds in d.by_project.items():
            project[name] += seconds
    active = sum(d.active for d in worked)

    def late(b: Block) -> bool:
        hour = dt.datetime.fromtimestamp(b.start, tz).hour
        return hour >= LATE or hour < DAY_STARTS

    streak = 0
    for i, d in enumerate(reversed(report.days)):
        if d.blocks:
            streak += 1
        elif i > 0:  # today may not have begun yet
            break
    return Totals(
        days_worked=len(worked),
        days=len(report.days),
        active=active,
        average=active / len(worked),
        longest_day=max(worked, key=lambda d: d.active),
        latest_finish=max(worked, key=lambda d: d.last - _day_start(d, tz)),
        earliest_start=min(worked, key=lambda d: d.first - _day_start(d, tz)),
        late_share=sum(b.length for d in worked for b in d.blocks if late(b)) / active,
        weekday_average={_WEEKDAYS[k]: sum(v) / len(v) for k, v in sorted(by_weekday.items())},
        projects=dict(project),
        streak=streak,
    )


def text(report: Report, tz: dt.tzinfo | None = None) -> str:
    """The report as plain text for a terminal."""
    sums = totals(report, tz)
    if sums is None:
        return "No prompt of yours in this window."
    lines = [
        f"Hours at the computer, from your prompts: {len(report.days)} days from "
        f"{report.days[0].date:%Y-%m-%d}.",
        f"A pause over {GAP / 60:.0f} min ends a block; a day starts at {DAY_STARTS:02d}:00.",
        "",
        "day         first  last   active  blocks  longest stretch  prompts  projects",
    ]
    for d in report.days:
        if not d.blocks:
            lines.append(f"{d.date:%a %m-%d}      -      -   0.0 h")
            continue
        stretch = f"{_hours(d.longest_stretch)} at {_clock(d.stretch_at, tz)}"
        lines.append(
            f"{d.date:%a %m-%d}   {_clock(d.first, tz)}  {_clock(d.last, tz)}  "
            f"{_hours(d.active):>6}  {len(d.blocks):>6}  {stretch:>15}  {d.prompts:>7}  "
            f"{_share(d.by_project, 3)}"
        )
    lines += [
        "",
        f"Worked {sums.days_worked} of {sums.days} days, {_hours(sums.active)} in all "
        f"({_hours(sums.average)} on a day worked). Current streak: {sums.streak} days.",
        f"Longest day: {sums.longest_day.date:%a %m-%d}, {_hours(sums.longest_day.active)}, "
        f"until {_clock(sums.longest_day.last, tz)}.",
        f"Latest finish: {sums.latest_finish.date:%a %m-%d} at {_clock(sums.latest_finish.last, tz)}. "
        f"Earliest start: {sums.earliest_start.date:%a %m-%d} at "
        f"{_clock(sums.earliest_start.first, tz)}.",
        f"After {LATE}:00 or before {DAY_STARTS:02d}:00: {sums.late_share:.0%} of the time.",
        "Average by weekday: "
        + "  ".join(f"{k} {_hours(v)}" for k, v in sums.weekday_average.items()),
        "Prompts by hour 00-23: " + _spark(report.hours_of_day),
        "Projects: " + _share(sums.projects, 8),
    ]
    if report.now_stretch:
        lines.append(
            f"Now: {_hours(report.now_stretch)} since {_clock(report.now_started, tz)} "
            f"with no pause of {PAUSE / 60:.0f} min between prompts."
        )
    return "\n".join(lines)


def as_json(report: Report, tz: dt.tzinfo | None = None) -> dict[str, object]:
    """The report as plain data for another program."""
    sums = totals(report, tz)
    return {
        "since": report.since,
        "hours_of_day": list(report.hours_of_day),
        "now_stretch_seconds": report.now_stretch,
        "days": [
            {
                "date": d.date.isoformat(),
                "first": d.first,
                "last": d.last,
                "active_seconds": d.active,
                "prompts": d.prompts,
                "longest_stretch_seconds": d.longest_stretch,
                "blocks": [
                    {
                        "start": b.start,
                        "end": b.end,
                        "prompts": b.prompts,
                        "projects": dict(b.seconds),
                    }
                    for b in d.blocks
                ],
                "projects": dict(d.by_project),
            }
            for d in report.days
        ],
        "totals": None
        if sums is None
        else {
            "days_worked": sums.days_worked,
            "days": sums.days,
            "active_seconds": sums.active,
            "average_seconds": sums.average,
            "longest_day": sums.longest_day.date.isoformat(),
            "latest_finish": sums.latest_finish.date.isoformat(),
            "earliest_start": sums.earliest_start.date.isoformat(),
            "late_share": sums.late_share,
            "weekday_average_seconds": dict(sums.weekday_average),
            "projects_seconds": dict(sums.projects),
            "streak": sums.streak,
        },
    }


def collect(conn: sqlite3.Connection, days: int, now: float, tz: dt.tzinfo | None = None) -> Report:
    """The report for the last ``days`` days from the bus database."""
    since = now - (days + 1) * 86400
    return build(human_prompts(conn, since), now, days, tz=tz)


def day_detail(report: Report, date: dt.date, tz: dt.tzinfo | None = None) -> str:
    """The blocks of one day, with the time of each project."""
    day = next((d for d in report.days if d.date == date), None)
    if day is None or not day.blocks:
        return f"No prompt of yours on {date:%a %Y-%m-%d}."
    lines = [f"{date:%a %Y-%m-%d}: {_hours(day.active)} in {len(day.blocks)} blocks."]
    for b in day.blocks:
        lines.append(
            f"  {_clock(b.start, tz)} to {_clock(b.end, tz)}  {_hours(b.length):>6}  "
            f"{b.prompts:>3} prompts  {_share(b.seconds, 4)}"
        )
    return "\n".join(lines)
