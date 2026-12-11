# Logs and records

Use this page to find what cabildo records about itself, and how to read it.

## What is recorded

| What | Where | Kept | Read it with |
|---|---|---|---|
| Daemon log, with a level | the journal of `cabildo-daemon.service` | the journal's policy | `cabildo service logs -f` |
| Pushes and other intents: queue wait, run time, each step with its time | table `intents` in `~/.cabildo/chat.db` | until pruned (#85) | `intent_wait`, `intents` |
| Guard denials by rule | table `events` in `~/.cabildo/metrics.db` | 30 days | `cabildo cost`, `standup` |
| Hook failures, and pushes denied because a hook failed | table `events` in `~/.cabildo/metrics.db` | 30 days | `cabildo cost`, `standup` |
| Hook fires, context injected, time per hook | table `hook_metrics` in `~/.cabildo/metrics.db` | 30 days | `cabildo cost` |
| Tag changes | table `session_tags` | until pruned | `sessions_list` |
| Browser tool calls and errors | `~/.cabildo/browser.log`, JSON lines | 1 MB, rotated | `tail` |

An event row never holds a command line. It holds the rule, the tool name or the error class,
the session and the project.

## Read the daemon log

1. All lines of the last hour:

   ```bash
   journalctl --user -u cabildo-daemon.service --since "1 hour ago"
   ```

2. Only warnings and errors:

   ```bash
   journalctl --user -u cabildo-daemon.service -p warning
   ```

3. One push. Every line of an action starts with `#<intent id>`:

   ```bash
   journalctl --user -u cabildo-daemon.service | grep "#4769 "
   ```

A line that is not `info` says its level after the time: `17:06:55 WARNING ...`. The end of an
intent says how long it ran: `■ #4769 done in 145s`.

## Count what was refused and what failed

```bash
cabildo cost --days 7
```

The section "Guard denials and hook failures" lists each kind and name with its count and the
number of sessions, then the hook failures per day. Example (output trimmed):

```text
   kind         name                count  sessions
   deny         push                   12         4
   deny         force-push              3         2
   hook_error   stop                    5         3
```

The kinds:

- `deny`: the guard refused a tool call. The name is the rule (`push`, `force-push`,
  `no-verify`, `destructive-git`, `commit-on-trunk`, `shared-checkout`, `notebook-write`).
- `hook_error`: a hook raised an error. The name is the hook event.
- `fail_closed`: the `pre_tool_use` hook failed on a `git push`, so the push was denied.

## Time of a push

The `result` of a push intent lists its steps: `rebase`, `provision`, `gate`, `push`, and
`gate-wait` when it waited for a free gate slot. Each has `s`, its seconds. Intents from before
this change have no `s`. `cabildo cost` shows the section "Push steps": runs, median, p95 and
maximum seconds per step.

## Not recorded yet

- One id that ties a request to its intent, its pipeline and its messages.
- The reason a hook was slow. `cabildo cost` shows how slow (`p95 ms`), not where (#86).
- Old rows of `transcript_messages`, `usage_messages` and `intents` are not pruned (#85).
