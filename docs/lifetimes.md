# Lifetimes

This page says when a session of an agent starts and ends, and what is left to build (LIFE-1).

A **conversation** is the transcript on disk and can be resumed. A **session** is one period when
its agent is up. A conversation never has two sessions at once. cabildo decides every change from
what it observes; the model may only ask.

## The states

`src/cabildo/lifetime.py` has the row (`Life`) and the allowed changes (`MODEL`). No code writes
through it yet.

| action | from | to |
|---|---|---|
| `start` | `new`, no transcript | `starting` |
| `resume` | has a transcript, no session | `starting`, lifts `do_not_resume` |
| `keep_resume` | as `resume`, without `do_not_resume` | `starting` |
| `prompt` | any state with a session | `working` |
| `rest` | any state with a session | `idle` |
| `wait` | any state with a session | `waiting` |
| `end` | any state with a session | `ended`, no role |
| `stop_resuming` | any | sets `do_not_resume` |
| `take_role`, `release_role` | with a session, holding | |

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

## Cut 2: starts and ends go through the model

1. Add a table of sessions, one row per session, with a unique index on the conversation for rows
   with no end. Additive migration: raise `store.SCHEMA_VERSION`.
2. Write a `Store` for one conversation whose `compare_and_set` is one transaction.
3. Move the writers: host start, resume and exit (`host.py`), `roles_keep`, wake and spawn
   (`actions.py`), the workspace resume and delete (`workspace/app.py`, `in_use.py`),
   `end_session` (`ending.py`), `idle_stop`, `move_db`.
4. A second resume raises `Refused`. A row whose process is gone gets `end` first.

## Cut 3: the hooks write the state

1. `session_start`, `prompt_submit`, `stop`, `session_end` and the permission prompt write
   `rest`, `prompt`, `wait` and `end`.
2. Roles move onto the session: `set_role` and `store`'s session writers.
3. Delete the tables `in_use` and `prompt_waits` (`prompts.py`) once nothing on older code reads
   them.
