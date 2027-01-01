# Lifetimes

This page says when a session of an agent starts and ends, and what is left to build (LIFE-1).

A **conversation** is the transcript on disk and can be resumed. A **session** is one period when
its agent is up. A conversation never has two sessions at once. cabildo decides every change from
what it observes; the model may only ask.

cabildo cannot stop a second `claude --resume` that a person types. It records the second process
and warns. See [Two processes on one conversation](#two-processes-on-one-conversation).

## The states

`src/cabildo/lifetime.py` has the row (`Life`) and the allowed changes (`MODEL`).
`src/cabildo/lifetime_store.py` is the only writer of three tables: `life_sessions`, one row for
each session, `life_processes`, the processes of an open one, and `conversations`, which has `do_not_resume`.

| action | from | to |
|---|---|---|
| `start` | `new`, no transcript | `starting` |
| `resume` | has a transcript, no session | `starting`, lifts `do_not_resume` |
| `keep_resume` | as `resume`, without `do_not_resume` | `starting` |
| `prompt` | any state with a session | `working` |
| `rest` | any state with a session | `idle` |
| `wait` | any state with a session | `waiting` |
| `join` | any state with a session | the same, one more process |
| `leave` | more than one process | the same, one process fewer |
| `end` | a session with one process | `ended`, no role |
| `fail_start` | `starting`, one process | `start_failed`, no role |
| `crash` | `working`, `idle`, `waiting`, one process | `crashed`, no role |
| `lose` | any state with a session, one process | `lost`, no role |
| `stall` | `starting`, `working`, `waiting` | the same, marked stuck |
| `stop_resuming` | any | sets `do_not_resume` |
| `take_role`, `release_role` | with a session, holding | |

## What a role gives a live session

`role_model(limit)` in `src/cabildo/lifetime.py` is the model of the properties that cabildo sets
on a session from its role while the session is up (LIFE-5). The model checker proves these:

- A session runs with the permission mode its role gave it at the start. The mode the caller of
  `sibling_start` asks for is ignored.
- Only a person changes the mode of a live session (Shift+Tab). The agent asking for one changes
  nothing.
- A change of the config does not change a session that is up. The next start uses it.
- No session runs with `bypassPermissions`. The config drops it.
- At most `max` sessions hold the seat of a role.
- The seat, the claims and the mode end with the session.
- Only the creator or the operator ends a session (LIFE-2, see `creation.py`).

Not modelled: which file a hook check allows, because that is a path and not a state; and what a
person does with their own keys. A test runs `start_command.command` and the config reader on
the same cases.

## Errors and lost states

| state | how cabildo decides it | who is told, once |
|---|---|---|
| `start_failed` | the process exited before any hook | creator, else you |
| `crashed` | the process exited with no `SessionEnd` hook | creator, else you |
| `lost` | the process was gone when the daemon started, as after a power loss | creator, else you |
| stuck (a mark, not a state) | no hook signal for the time below | creator, else you |

An exit is on purpose, and ends as `ended`, when `SessionEnd` ran, the process switched to another
conversation, or the conversation has `do_not_resume`.

cabildo never kills a stuck session. The next hook takes the mark off.

After two `start_failed` in a row the conversation gets `do_not_resume`, and you are told too. A
person can still resume it.

The timeouts are settings. 0 turns a report off.

```toml
[lifetime]
start_timeout_seconds = 60
stuck_working_minutes = 30
stuck_waiting_minutes = 30
```

After a reboot or a daemon restart:

1. The daemon ends every session whose process is gone, before it resumes anything. A resume from
   the workspace does the same for its own conversation.
2. `lost` does not set `do_not_resume`, so kept roles and the workspace resume it.
3. You get one message that lists the lost sessions.

A new hosted session that exits before its first hook has no conversation id yet, so it is not
recorded or reported.

## Who created which agent

`src/cabildo/creation.py` is the model of the creation tree (LIFE-2). Each agent has one creator:
another agent or the operator. It is stored in the column `creator` of `conversations`, written
only through the model (`creation_store.py`). `siblings` shows it.

| action | by | what changes |
|---|---|---|
| `create` | the operator, or an agent with a session, up to depth 2 | a new agent with a session |
| `resume`, `exit` | the agent itself | a session starts or ends. The tree stays |
| `stop` | the creator or the operator | the session ends (`sibling_kill`, GC-5) |
| `keep` | the creator or the operator | GC-5 does not end it |
| `delete` | the creator or the operator, when there is no session | children go to its creator |
| `replace` | `/clear` and `restart` | the new conversation takes the creator and the children |

A question goes to the nearest ancestor with a session, else to the operator (ATTN-10), and the
operator is told once. So do the reports of a session that waits or was interrupted.

A process is in at most one open session. When it switches (`/clear`, `/resume`), `SessionStart`
takes it off the old one, also when the `SessionEnd` hook was lost.

GC-5 ends a child only in its first session, unless it is kept. `sibling_kill` is refused to an
agent that is not the creator. `sessions_trash` is refused to an agent for a conversation that
another agent created; one that the operator created needs `made_from` as before.

A session started by an older cabildo has no `creator` stored: its environment and the host
record are read for it.

## Two processes on one conversation

This breaks the rule of one session at a time. cabildo observes this state; it cannot forbid it.

- One session stays. The second process joins it.
- The exit of one process ends nothing: the claims and the role stay.
- The session ends when the last process exits.
- The person gets a desktop notification, and each process shows a warning once.
- cabildo closes neither process.

A process is known by its pid and its start time with the boot id, so a reused pid does not match.
Both processes share the claims, the role, the state and the messages.

## A session that stopped at an interrupt

A hosted session that another agent started, stopped with Esc, and got no prompt for 1 minute:
the daemon sends its creator one message for that interrupt. The creator can continue it with
`sibling_send`. cabildo does not continue it.

## What Claude Code does

Measured with Claude Code 2.1.358 or read in its hook documentation.

- `claude --resume` keeps the session id.
- `SessionStart` sends `source`: `startup`, `resume`, `fork`, `clear`, `compact`.
- `/clear` and `--fork-session` give a new id, so a new conversation. `/compact` keeps it.
- `SessionEnd` sends `reason` `clear` on `/clear`.
- `PermissionRequest` does not fire for a sandbox network prompt (`Notification` with
  `permission_prompt` does) or an MCP question (`Elicitation` does). `AskUserQuestion` and plan
  approval: not documented, test them before using it.
- `Stop` does not fire when a person presses Esc. The `Interrupt` hook does.

## Using the model

- `musil.check` finds broken invariants and deadlocks. Liveness needs `check_liveness`.
- A `Machine` action that changes two rows needs both rows in one state, written in one
  transaction. `/clear` is such a case: one session ends and another starts.
- Import `lifetime` inside a function: it imports `musil` at the top, and a wrong `musil` must
  stop only what uses it (REL-13).

## What writes through the model

- Session host: a command with `--resume` opens the session first and is refused if one is open.
  The exit of the process ends it.
- Kept roles and wake: `keep_resume`, which `do_not_resume` refuses.
- Hooks: `SessionStart` opens the session and writes idle (not for `compact`).
  `UserPromptSubmit` writes working, `Stop` and `Interrupt` idle, `PermissionRequest` waiting,
  `SessionEnd` takes its process off and ends it if that was the last. A tool that ran after its prompt writes working.
- `set_role` and `take_role` put the role on the session.
- `end_session`, `idle_stop`, delete, `/clear` and `claude -p` runs set `do_not_resume`.

The daemon ends a row whose process is gone, at its start and on each pass of the kept roles
(`lifetime_store.reconcile`).

## Other models

| part | states | transitions | who decides | how cabildo knows | invariants |
|---|---|---|---|---|---|
| role seat (`role_seats.py`) | held or not, for one conversation and one role | `take`, `keep`, `release`, `end` | cabildo, when a session asks with `set_role` or starts with `CABILDO_ROLE`; a person with a tag | the role on the open row of `life_sessions`, and its process id | at most `max` holders; an ended session holds none |
| claim (`claims.py`) | `free`, `mine`, `other`, as one session sees one resource | `acquire`, `release`, `holder_ends` | cabildo, when a session asks with `claim` or `release` | the row in `claims`, its `expires_at`, and the end of the holder's session | a held claim is not taken; it leaves its holder only by a release or the end of its session |
| grant (`grants.py`) | `none`, `requested`, `granted`, `denied`, `revoked` | `request`, `grant`, `deny`, `revoke`, `admit` | the project that owns the resource, or a person | the row in `grants` | access starts only from a decision and ends only by a revoke |
| host process (`host_process.py`) | `absent`, `hosted`, `hung_up`, `ended` | `host`, `hang_up`, `exit` | the session host | it started or adopted the process, sent SIGHUP, or saw the terminal close | one process has one terminal in the host; an entry ends only when its terminal closed. The end of a hosted process also ends its session and frees its claims |
| queued intent, such as a push (`intents.py`) | `pending`, `running`, and the ends `done`, `failed`, `rejected`, `expired`, `dry_run`, `unverified` | `claim`, `requeue`, `reap`, `end_*` | the daemon | it runs the intent itself; a worker process that is gone is reaped | runs only after a claim from a free lane, with a gate free for a push; only `requeue` puts it back; an ended intent stays ended |
| Jupyter runner (`jupyter_model.py`) | `off`, `stopped`, `up`, `paused` | `start`, `autostart`, `pause`, `resume`, `exit`, `stop` | a person or an agent; the daemon for `autostart` and `memory_max` | `state.json`, the `stopped` marker, and the server's process | one server for each runner; the daemon does not start a stopped one; a paused one runs again only on request |
| browser server (`browser/slot_model.py`) | `free`, `held`, for one project at the host Chrome or Firefox starts | `connect`, `leave` | the native messaging host; the server itself lets go after a time with no call | the server's socket connects or closes | one server for each project; with an extension that keeps projects apart, another project does not keep one out (BROWSER-8) |
| role properties (`lifetime.role_model`) | a live session's seat, mode, claims and creator | `start`, `config_*`, `person_sets_*`, `claim`, `end`, `creator_stops` | the role and cabildo at the start; a person for the mode | the config, and the command line cabildo built | mode = the role's, unless a person changed it; at most `max` holders; no bypass; seat and claims end with the session |
| wake (`wake_model.py`) | whether a process runs the conversation, `do_not_resume`, and the wakes in the last hour | `wake` | the daemon, when a sender asks with `wake=true` | the process list, `conversations`, and the `done` wake intents | at most `max_per_hour`; a running conversation is not woken; one ended on purpose is not woken |

A session counts as a holder while its process runs, however long it has been quiet. A session
with no row in `life_sessions` (no hooks) counts while it was seen in the last half hour. A
person's tag may go past `max`. A resumed session whose role has filled loses the role and gets a
message.

## Left to do

- Routing to a role (`held_roles`) still reads `sessions.role`.
- The tables `in_use` and `prompt_waits` are no longer read or written. Drop them, and raise
  `SCHEMA_MIN_READER`, after Jorge restarts the processes that use the database.
- Interrupt reports cover only hosted sessions that another agent started. A role's ask target
  is not told.
