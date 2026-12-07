# Hours at the computer

Use this to see how long, until what time and on which projects you work. Run `cabildo hours`.
cabildo only reports. It never interrupts you.

```bash
cabildo hours              # the last 14 days
cabildo hours --days 60    # a longer window
cabildo hours --day 2026-12-02   # the blocks of one day
cabildo hours --json       # as data, for another program
```

## Health

Use this to see your real time at the computer and to keep some time free. All of it is off until
you turn it on in `~/.cabildo/config.toml`, then run `cabildo service reload`:

```toml
[health]
presence  = true                        # note once a minute whether you are there
protected = ["weekends 14:00-24:00"]    # time you want to keep free of work
remind    = false                       # one notification when protected time starts
```

`cabildo hours` then adds:

- **At the computer:** hours per day, longest sitting and breaks (5 minutes away ends a sitting).
- **Protected time:** the days you kept it (under 15 minutes of work) and the hours inside.
- **While you were away:** the hours agents worked when you were not there.

Presence comes from the desktop: how long the keyboard and mouse are idle and whether the screen
is locked. It works on GNOME on Linux, and counts only from the day you turn it on. One bit per
minute is stored, "there" or "away": no keys, windows or screens. A minute with no note counts as
away, and a minute inside a block of your prompts counts as "there".

A window is days and a time: `weekends`, `weekdays`, `daily`, or `mon,wed`, then
`HH:MM-HH:MM` (up to `24:00`). With `remind = true` you get one notification per window and day,
the first minute you are at the computer inside it.

## Ask an agent

Ask any session "how long did I work this week". It calls the `hours` MCP tool and gives you the
same numbers. Agents are told to call it only when you ask, and not to nudge you about it.

## What it shows

- **Per day:** first and last prompt, hours of work, number of blocks, the longest stretch and
  when it began, prompts, and the top projects.
- **Totals:** days worked, average on a day worked, the longest day, the latest finish, the
  earliest start, and the share of time after 21:00 or before 04:00.
- **Patterns:** the average by weekday, prompts by hour of the day, and the time by project.
- **Now:** how long the current stretch is, while you are still sending prompts.

## How it is counted

The only signal is the time of each prompt you typed in a Claude Code session. Reading and
thinking leave no mark, so the numbers follow your prompts and are not a stopwatch.

| Word | Meaning |
|---|---|
| Block | Prompts with no gap over 30 minutes. It lasts from the first prompt to the last, plus 5 minutes. |
| Stretch | Prompts with no gap over 10 minutes. It shows how long you went on without a pause. |
| Day | It starts at 04:00, so work after midnight belongs to the evening before. |
| Project time | The time between two prompts goes to the project of the first prompt. |

Not counted: messages from the push plugin, loop and cron prompts, compaction summaries, sessions
that an agent started, and a long text that repeats three times or more (a script sends it).

The data starts when the daemon began to read transcripts (2026-09-14 on this machine). Times
use the clock of this computer.
