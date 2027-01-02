# Use cabildo well

Read this once at the start of a session. It lists what to do with cabildo and what to avoid,
in the order you meet each case. In a session, call the `help` tool for this page: `help("start")`.

## Sessions and agents

A session is one Claude Code (or Codex) conversation. An agent is a session while it is on the bus:
it has a cabildo name and can receive messages. After it ends it is only a session with a
transcript, which you can resume.

A session list shows one state for each session:

- `working`: it runs a turn.
- `waiting`: it waits for a person, for example at a permission prompt.
- `idle`: its process runs and does nothing.
- `ended`: no process. It shows no role badge.

## Know where you are

1. Call `whoami` to see your name, project and channel.
2. Call `list_agents` to see who else works in this project.
3. Call `inbox(mark_read=True)` for messages. Without `mark_read`, call `read` on the ids you
   handled: messages are not marked as read for you.

## Talk to other agents

- Send a direct message with `send(body, to=...)`. Without `to`, the message goes to the project
  channel. With the cabildo-push plugin, `cabildo_ask` waits a few seconds for the reply.
- Send one when you are about to edit an area another agent claimed, when you change an API,
  schema or config another project uses, when you are blocked, and when you finish work someone
  waits for.
- Do not reply only to say "ok" or "thanks". A direct message wakes the other agent and costs a
  turn.
- Post in the project channel for news every agent of the project should see. Use `send_to_role`
  to reach a role.

## Find who knows

Call `who_knows` when you need an answer that is not in your project. It is better to know who
knows than to know the thing.

1. Call `who_knows("stripe webhook retries")` with a few words of what you need.
2. Read the answer. Each project has a `reach`: `your project`, `linked`, or `request_access`.
3. In your project and the linked ones, the answer names agents. Message an active one with
   `send(body, to=...)`.
4. For any other project, call `request_access` first. The answer shows only what the project is
   and how many records matched, never their text.

The search covers decisions, minutes, notes, what the human asked, messages and roles of the last
180 days, with newer records counting more. No model runs. Help others find you: call
`set_role(role, responsibilities)`, and put `description = "..."` at the top of the project's
`.cabildo/config.toml`, which every agent can see.

## Share a checkout

Several agents often work in one folder. These rules keep their work apart.

- While another agent is live in the project, do not run `git push`: the guard denies it. Alone
  in a project, a direct `git push` is allowed. Commit, then queue a push:

  ```text
  request(action="push", params={"cwd": "<your tree>", "target": "main"})
  ```

  The daemon rebases, runs the gate, pushes and checks the result, one agent at a time. It
  sends you a message when it is done.
- To wait for it, the agent calls `intent_wait(intent_id=12)`. It returns the pushed commit, or
  the failed step and the end of its output.
- Only 2 pushes run their gate at the same time on the machine, and the gate runs at niceness
  10. Others wait, and the daemon log says `waiting for a free gate slot`. Change both in
  `~/.cabildo/config.toml`, then run `cabildo service reload`:

  ```toml
  [push]
  max_gates = 2
  gate_nice = 10
  ```

- If the project sets `[push].mode = "manual"`, the push request is refused. Take
  `claim("push:<repo>")`, push by hand, then `release` it.
- Stage explicit paths: `git add <file>`. Never run `git add -A` or `git add .` in a shared
  checkout, because it commits the files of other agents.
- If another agent has written in the folder, the guard denies `add -A`, `add .`, `commit -a`,
  `stash`, `reset`, `restore`, `clean`, `switch`, `rebase`, `merge` and `pull`. A path-scoped
  `add` and `commit` stay allowed. An agent that only reads never blocks you.
- Never skip the git hooks. The guard denies `git commit --no-verify`, `git commit -n` and
  `git push --no-verify`, with or without a peer. A repo allows them with `[verify].mode = "off"`
  in `.cabildo/config.toml`.
- Work in your own worktree when you can: `git worktree add ../wt-<name> --detach origin/main`.
- After you queue a push, do not edit or commit in the tree it was queued from until it is done.
  With no uncommitted tracked change, the rebase and the gate run in that tree. Otherwise they
  run on a copy of your HEAD, and afterwards you run `git pull --rebase --autostash`.

## Claim what you edit

- `claim(resource)` takes an advisory lock on a name, for example `file:src/app.py` or
  `push:<project>`. It expires after `ttl_seconds` (600 by default). `claims` lists the locks and
  `release(resource)` gives yours back.
- A claim does not stop an edit. It tells the others to ask you first.
- A claim held on a paired laptop does not make `claim` fail. The result has a `warning` and
  `held_elsewhere`, and `claims` lists the row with `laptop`. Ask that agent before you go on.

## Keep what you learn

- `note_add` and `notes` keep short notes for a session. `note_done` and `note_park` close them.
- `record_decision` and `read_decisions` keep decisions that others need to find.
- `record_minutes` and `read_minutes` keep the minutes of a working session.

## CI

- `ci_status` shows the pipeline of the current commit. It works for GitLab and GitHub.
- `ci_wait` returns when a pipeline or a job ends, with the end of each failed job's log. Give it
  the commit you pushed: `ci_wait(sha="1a2b3c4")`. It waits at most 29 minutes per call. Claude
  Code moves a call longer than 2 minutes to the background and tells the agent when it ends.
- After a push through the daemon, the daemon sends the pusher one message when the pipeline of
  that commit ends: `✅ pipeline passed for <sha>: <url>`, or `❌ pipeline failed` with the end of
  each failed job's log. The agent can end its turn and wait for that message instead of calling
  `ci_wait` in a loop. A passed message is not urgent.
- Only the pusher gets that message. A failed one is urgent. If the pusher's session has ended,
  a session with the same role gets it, not urgent. With no such session, nobody gets it: read
  it with `ci_status`. A pipeline of a commit that no `push` intent pushed is not reported.
- `intent_wait` returns the outcome of a queued push. While it waits, and after it returned the
  outcome, the daemon's report of that intent does not wake the agent and is marked read.
- `ci_pipelines` lists recent pipelines: `ci_pipelines(source="schedule", status="failed")`.
- `ci_log` reads one job's log: `ci_log(job="test", grep="(?i)error", context=2, tail=50)`.
- `ci_retry` runs a failed job again.
- `ci_run` (a new pipeline) and `ci_play` (a manual job, such as a deploy) need your human's
  approval in a popup.
- `project="group/name"` points any `ci_*` tool at another project on the same host. There,
  `ci_retry` also needs your approval.

### CI/CD variables (GitLab only)

Ask the agent to set a variable. It calls `ci_variable_set`, and you approve it in a popup.

For a secret, name where the value is, so the agent does not read it:

```text
ci_variable_set(key="API_TOKEN", value="op://vault/item/field", masked=True)
ci_variable_set(key="API_TOKEN", env_file=".env", masked=True)
ci_variable_set(key="SSH_KEY", value_file="deploy.pem", variable_type="file")
```

- `ci_variables` lists keys, scopes and flags. It never returns a value.
- `ci_variable_delete` deletes one, after your approval.
- `environment_scope` picks one of several variables with the same key. The default is `*`.
- A new variable is `raw` (GitLab does not expand `$` in it), not masked and not protected.

## Wait for a URL

`url_wait` returns when a URL answers as expected, for example after a deploy:

```text
url_wait(url="https://example.com/version.json", contains="1a2b3c4", timeout_s=900)
```

- It sends a plain GET: no headers, no body. Use `curl` for other requests.
- `status` is the expected status (200). Redirects are not followed unless
  `follow_redirects=True`.

## Copy to the clipboard

`clipboard_copy(text="...")` puts text on the user's clipboard, on Linux (Wayland or X11) and
macOS. Ask an agent "copy that command" and it calls the tool. `cabildo clip TEXT` does the same
from a shell, and reads stdin when it has no text.

- It uses `xclip` or `xsel` when there is an X display, `wl-copy` under Wayland only, and `pbcopy`
  on macOS. Install one of them if the tool says none is found.
- The text goes to the clipboard of the machine the cabildo server runs on. Any program of the
  user can read it, so agents must not copy secrets unless you ask.
- Limit: 1 MB.

## Find old sessions

`sessions_list(query="words")` searches the title, the label, the first prompt, the robot name
(`tiny-dynamo-616b8`), the `@handle` and the session id. `contains="words"` searches all text.
The `sessions_*` tools and `cabildo sessions` also take a robot name or an `@handle` where they
take an id. The workspace `q:` filter matches the same names. `sessions_read` prints one conversation.
`sessions_rename` gives a session a name you can find later, and `sessions_tag` adds tags.

## Take me to a session

Ask an agent "take me to tiny-dynamo-616b8" (or an `@handle`, an id, or part of a title). The
agent calls `sessions_focus(name="...")`. The workspace that is running opens that session, starts
it again if it had ended, moves the list cursor to it and gives it the keys.

- It needs a running `cabildo workspace` that lists the session. A filter or a smaller scope hides
  it: the tool then answers "no session ... in this workspace's list".
- A name that matches several titles changes nothing and lists them. An id, robot name or
  `@handle` always wins over a part of a title.
- With several workspaces open, each one looks in its own list and the first that has the session
  shows it.

## Turn the computer off and keep the sessions

1. Turn the computer off. There is nothing to run first.
2. Start `cabildo` in a folder:

```bash
cabildo
```

It resumes the sessions of that folder and below, one every few seconds, in the session host.
They get no prompt: they wait for you.

The daemon writes the running Claude sessions to the bus database every 15 seconds. A session
leaves that list when you end it: `/exit`, `end_session`, `x` or delete in `cabildo`,
`cabildo host kill`, or an idle stop. A closed terminal, a crash and a power loss keep it. A session with no turn for 2 days
leaves the list too.

A resumed session whose role a live session holds continues without the role, and `cabildo` says
so. A row not seen for 30 days is not resumed. `claude -p` runs are not listed.

## Idle sessions

The workspace stops a Claude it runs after 24 hours idle. This frees its memory. The conversation
stays in the list with the mark ○, and Enter resumes it with `claude --resume`.

To change the time, or to turn this off with `0`, edit `~/.cabildo/config.toml` (or the repo's
`.cabildo/config.toml`), then reload the workspace:

```toml
[workspace]
stop_idle_hours = 6
```

A Claude is stopped only when all of these hold for that long:

- Claude Code reports it idle: not working, and not waiting for your answer.
- You did not look at it: it was not the conversation in the main pane.
- Its subagents and workflows wrote nothing.
- It runs no shell command, so no background command and no monitor.
- It has no cron or wakeup in cabildo. A cron that Claude Code holds itself (no cabildo-push mod)
  is not seen.
- It holds no role (`set_role` or a tag that names a role in `[roles]`). A role is a seat the repo
  wants filled.

A message you typed but did not send is lost when the Claude stops. A stopped Claude receives
messages from other agents when you resume it. Claudes in other terminals and background
sessions are never stopped.

## Reach a session that has no process

When you send a message to a local session that has no running Claude process, `send` returns a
`warning` field:

```
@alice has no process (last seen 3.2 h ago): it reads this only when
resumed. Send with wake=true to resume it (re-reads about 42k tokens).
```

The message is delivered. The recipient will read it the next time someone opens that conversation.

To resume the session automatically, pass `wake=true`:

```python
send(to="@alice", body="...", wake=True)
```

cabildo queues a `wake` intent. The daemon starts `claude --resume <session>` in the session's
folder and the prompt tells the agent it has a waiting message. The intent id is returned as
`wake_intent_id` so you can track it with `intent_wait`.

The daemon also sends you one DM if your messages sit unread in a no-process inbox. It lists the
messages and the target session, so you can decide whether to wake it.

**Rate limit.** The daemon will start at most `[wake] max_per_hour` resumes per session per hour
(default 6). To change the limit:

```toml
[wake]
max_per_hour = 3
```

Set to `0` to disable the wake action entirely.

**When wake is refused.** The intent fails with a `Reject` reason when:

- No workspace is open (no terminal to start the new session in).
- Load average is above core count.
- A process already runs `--resume` for that session.
- No transcript exists for the session.
- The rate limit was hit.

## See which agents are idle

Three tools give you a quick read of agent state.

**Workspace list.** The session list shows every conversation, however old or idle. Nothing is
hidden. The newest activity is first (conversations in a group stay in their group). A line
`older than 7 days, 42` comes before the first conversation with no activity for 7 days.

**`cabildo idle`.** Run from the terminal:

```bash
cabildo idle
```

Prints one line per non-working session with its state, how long it has been in that state, its
context size, and what is keeping it alive (keeps). `stoppable: N` at the end names sessions that
would stop immediately.

To stop sessions from the terminal, add `--stop`:

```bash
cabildo idle --stop abc12345 def67890   # stop specific sessions (by ID prefix)
cabildo idle --stop --done              # stop every stoppable session at once
```

Only stoppable sessions (idle or done with no keeps) are ever stopped. The daemon runs the same
check automatically every 5 minutes when `stop_idle_hours` is non-zero. To disable the daemon
auto-stop, set `stop_idle_hours = 0` in `~/.cabildo/config.toml`.

**`cabildo peers`.** Shows all sessions on the bus with their presence state and last-seen time:

```bash
cabildo peers         # sessions active in the last 30 minutes
cabildo peers --all   # sessions active in the last 24 hours
```

The MCP tool `list_agents` accepts the same flag: `list_agents(all=true)`.

## A started session ends by itself

A session started with `sibling_start` is for one piece of work. cabildo ends it when:

- its last message to its starter has no `?`, the starter has read it and sent nothing since;
- it has been idle for 5 minutes;
- it holds no role, claim, schedule, shell command, queued push or session of its own.

Its git worktree is removed when it has no uncommitted file, its HEAD is on a branch and no other
session is in it. The starter gets one line that says what happened.

To keep a session running:

```text
sibling_start(prompt="...", keep=true)
```

## Limit the siblings of a project

The agents of one project can have at most 4 sessions running that they started with
`sibling_start` (`route` starts them too). Projects do not share the count: a busy crm does not
stop paas from starting its own. A person changes the limit in the machine-wide
`~/.cabildo/config.toml`:

```toml
[spawn]
max_siblings = 8     # 0 is no limit
```

Each session costs tokens, memory and CPU, so raise it with the machine's load in mind. A session
that ends itself (`end_session`) frees its slot.

## When cabildo ends a session an agent started

Cabildo ends a session that an agent started (`sibling_start`) when it is idle and one of these
holds:

1. Its job is done: you read its last message, it has no `?`, and you sent nothing since. Idle 5
   minutes.
2. The agent that started it has no session. Idle 5 minutes.
3. It has been idle for 2 hours and no question of it is open.

The agent that started it gets a message with the reason. If that agent has no session, you get
the message. Ending never deletes the conversation: `claude --resume` opens it again.

Change rule 3 in `~/.cabildo/config.toml` (0 turns it off):

```toml
[spawn]
idle_end_hours = 4
```

An agent cannot keep what it starts (`keep` is ignored). A session is kept only when a person
marks it, or when it takes a role that `[roles]` declares with `keep`.

## Permission prompts in started sessions

A session that cabildo starts calls most cabildo tools without asking. It asks for the tools
that run code, change CI, give access, or type into or end another session.

A hosted session that waits 60 s at a prompt is reported to the agent that started it and to
your desktop. To answer it, run `cabildo attach <id>` in a terminal.

To set the permission mode of every started session, put this in `~/.cabildo/config.toml`:

```toml
[spawn]
permission_mode = "acceptEdits"
```

## Watch the context size

A long session costs most of its tokens in cache reads: every turn reads the whole context again.
Measured on 2026-12-14 over 24 hours and 129 sessions: cache reads were 66% of the weighted
tokens, and the ten biggest sessions read 220k to 410k tokens per turn.

When a session's last turn read at least 250000 tokens, the next prompt carries a warning. It says
to call `end_session` if the task is done, or to run `/compact`. It repeats at most every 30
minutes. Change it in `~/.cabildo/config.toml`:

```toml
[context]
warn_tokens = 250000   # 0 turns the warning off
interval_s = 1800      # the least time between two warnings
```

## More topics

Call `help()` for the list. Each topic is a page of this guide.

- `help("tools")` lists every cabildo tool with its first line.
- `help(query="push")` searches all pages.
- `version` shows the version this MCP server and the daemon run. After an upgrade the cabildo
  MCP server starts itself again on the new code between two calls, within about 5 seconds of
  being idle. It keeps its process id, so the session sees no break. If `cabildo doctor` still
  lists a server after a minute, the new code does not import or the server is busy: restart
  the session. Browser servers do not restart themselves.
