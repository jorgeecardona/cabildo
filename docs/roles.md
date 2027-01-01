# Roles

Use roles to split work between sessions, for example product, design and backend. Several
sessions can hold the same role.

## Define roles

Write each role in `.cabildo/config.toml`. The text is the role description. Cabildo shows it to
the session verbatim and adds no rule of its own, so write what the role does, what it does not
do, and which role to ask instead.

```toml
[roles]
product = "Owns needs, priorities and acceptance. Writes no code. For anything technical, ask the backend role."
backend = "Owns src/ and tests. Asks the product role when a requirement is unclear."
```

## Limit a role

Write a role as a table to set how many sessions may hold it.

```toml
[roles]
docs = "Owns docs/ and CHANGELOG."          # a string: no limit

[roles.pm]
text = "Owns needs and priorities. Writes no code."
max = 1                                      # a singleton

[roles.backend]
text = "Owns src/ and tests."
max = 3                                      # a pool of up to 3
keep = 1                                     # the repo wants 1 running
model = "opus"
prompt = "Read AGENTS.md, then take the next ready issue."
```

| Key | Default | Meaning |
|---|---|---|
| `text` | empty | The role description. |
| `max` | 0 | Most live conversations that hold the role. 0 is no limit. |
| `keep` | 0 | How many the repo wants running. Only reported, never started. |
| `model` | empty | The model to start a session of this role with. |
| `prompt` | empty | The first prompt to start it with. |
| `permission_mode` | empty | The `--permission-mode` of every session that starts with the role (`auto`, `acceptEdits`, `plan`). See [Set the permission mode of a role](#set-the-permission-mode-of-a-role). |
| `poke` | off | How long a holder may be quiet before the daemon sends it a digest. See [Poke a quiet holder](#poke-a-quiet-holder). |
| `open` | false | The workspace resumes the role's last conversation when it starts. See [Open a role when the workspace starts](#open-a-role-when-the-workspace-starts). |
| `per` | empty | What one session of the role is held for. See [One role for many projects](#one-role-for-many-projects-or-tasks). |
| `path` | empty | The folders of the repo the role is about. See [Roles in a monorepo](#roles-in-a-monorepo). |

A `keep` above `max` is lowered to `max`. A wrong type is ignored.

When a role is full:

- `set_role` and `CABILDO_ROLE` are refused. The error names the holders.
- An agent that adds the tag with `sessions_tag` is refused the same way.
- A person who tags a session in the workspace or the panel is never refused.
- A holder whose session ended does not count, so a new session takes the role.
- Two ids of one continued conversation count as one holder.
- Only sessions on this machine count. Tags are local to the machine.

The check and the write share one transaction: two sessions that take a singleton at once cannot
both win.

## One role for many projects or tasks

Set `per` when one kind of work covers many things: a researcher for each idea, a DevOps for each
repo, a reviewer for each issue. You write the role once. A session holds it for one value.

```toml
[roles.researcher]
text = "Researches {project}. Writes results for {project} only."
prompt = "Read the board of {project}."
per = "project"        # any label: "project", "epoch", "task", "need"
max = 1                # one researcher for each value
```

A session takes an instance with the role name, a colon and a value:

```text
set_role("researcher:onebit")
sibling_start(role="researcher:small-models")
```

Rules:

- The value is lowercase letters, digits and `. _ # / -`, for example `onebit`, `epoch-3`, `#75`.
- `{project}` (the label you set) is replaced by the value in `text` and `prompt`.
- `max` counts for each value. A second `researcher:onebit` is refused. `researcher:small-models`
  is a different instance.
- `keep` is ignored for a role with `per`. The daemon cannot know which values exist, so it never
  starts an instance. A person or a manager role starts it.
- `poke` applies to each instance.
- `roles` and `standup` show the role (`researcher 0/1 · per project`) and one line for each live
  instance (`researcher:onebit 1/1 · held by @ana`).
- A tag with the full name (`researcher:onebit`) holds the instance, and it follows the
  conversation across `continue` and `/clear`, as a plain role does.
- A colon on a role with no `per` is not an instance. `pm:foo` stays a freehand string.

Not built yet: a message to `researcher` that reaches every instance, routing by value, retiring
an instance when its work ends, and a list of values with no holder.

## Roles in a monorepo

Give a role the folders it owns with `path`. Write one folder or a list. A folder is relative to
the repo root.

```toml
[roles.api]
text = "Owns the API."
path = "apps/api"

[roles.web]
text = "Owns the web app and the shared core."
path = ["apps/web", "packages/core"]
```

What `path` does:

- `route` sends a goal that names a path to the holder of the role that owns it. `apps/api` owns
  `apps/api/main.py`, not `apps/api-gateway`. The longest folder wins. Two roles with the same
  folder give no match, and the route stays as it was.
- A role named in the goal beats a path. The words of a path are not role names.
- A session that starts for the role starts in its first folder that exists: `route`,
  `sibling_start(role=...)` with no `cwd`, and `[roles] autostart` for a new session.
- `roles`, `standup` and the workspace list show the folders on the role's line.

What `path` does not do:

- It does not give the role to a session started in that folder. Take it with `set_role`.
- It does not change the limit. `max` and `keep` count by role name, so two folders with two
  limits are two roles.
- Only the repo's own `.cabildo/config.toml` sets it. A `path` in `~/.cabildo/config.toml` is
  ignored, because it would apply to every repo that has a role of that name.
- An absolute path, a path with `..` and a value that is not text are ignored.

A package that is its own team can instead be pinned as its own project with
`cabildo add --project <name> <dir>`. Use `path` when one team works in several folders. Use the
pin when the folder has its own roles, its own channel and its own agents.

## Share roles with the repos below a folder

Write the roles once in a folder above your repos. Every repo below it reads them.

For example, `oss/.cabildo/config.toml` holds the roles, and `oss/musil` and `oss/statsx` have no
role config of their own:

```toml
[roles.staff-engineer]
text = "Fixes issue {per}."
per = "issue"
max = 1
```

How it works:

1. A repo looks for the nearest `.cabildo/config.toml` above its own folder. It stops at the first
   one it finds.
2. It takes only the `[roles]` table. Every other table (`[push]`, `[link]`, `[project]`) is
   ignored, and so is `autostart`.
3. A role in the repo's own `.cabildo/config.toml` wins. A field the repo leaves out comes from the
   folder above.
4. `~/.cabildo/config.toml` is never a folder above. It still applies to every repo, as before.

Counting:

- `max` counts across the whole folder. With `max = 1` on `staff-engineer:musil#12`, one holder in
  `oss`, `oss/musil` or `oss/statsx` fills it.
- A role that the repo writes itself keeps its own count for that project.
- `path` in the folder above is ignored, because it is relative to a repo root.

Starting and poking:

- The roles that the folder above writes are kept and poked by the project of that folder. A repo
  below it reports `keep 0` for them, so the daemon starts nothing there.
- Take an inherited role in a repo with `set_role`, as for any role.

## Keep roles running

Set `autostart = true` in `[roles]` to have the daemon start sessions for the roles that are short
of `keep`. A project opts in; the default is off, because a session costs tokens.

```toml
[roles]
autostart = true

[roles.pm]
text = "Owns needs and priorities. Writes no code."
max = 1
keep = 1
model = "opus"
```

Each minute the daemon checks every project it knows: the folders pinned in the registry, and the
folder where each project has most sessions. Only a main checkout counts, not a git worktree. For a role with fewer live holders
than `keep` it does one of two things:

1. It continues the last conversation of the role (`claude --resume`). The conversation and the
   role come back, because `--resume` keeps the session id.
2. With no last conversation, it starts a new session with the role's `model` and `prompt`.

`autostart` and `keep` cost tokens and start sessions on one machine, so set them for this machine
in `~/.cabildo/config.toml`, not in the repo:

```toml
[project.tyko.roles]
autostart = true

[project.tyko.roles.pm]
keep = 1
max = 1
```

A role that the repo writes as plain text (`pm = "..."`) keeps these limits: the text becomes its
`text`. A key that the repo sets in a `[roles.pm]` table wins over the machine for that key.

Rules:

- One start per pass. Nothing starts while the load average is over the number of cores.
- A role starts at most 3 times an hour, so a session that ends at once is not started forever.
- The session asks a person to approve each tool. Answer it with `cabildo attach <id>`.
- The role is set by `CABILDO_ROLE` at start, so `max` still applies.

A conversation that a process already runs (`claude --resume <id>`) is not resumed again. The
daemon and the workspace (`open = true`) both resume a role's last conversation, and without this
check each started its own Claude on the same transcript. The daemon logs `already runs as <id>`
once and waits until that process ends.

## Wait for an open workspace

The daemon starts kept roles and watches them only while a cabildo workspace is open on this
machine. After a reboot, with no workspace open, nothing starts, nothing uses tokens and nothing
alerts. Open `cabildo` and the daemon starts the missing roles within a minute.

To keep a role running with nobody at the machine (an `on-call` role, for example), set this in
`~/.cabildo/config.toml`, then run `cabildo service reload`:

```toml
[roles]
autostart_without_workspace = true
```

## Get an alert when a kept role is down

While a workspace is open, the daemon checks every minute which roles with `keep` have no session. A role that stays without
one for 10 minutes raises the condition `role-down:<project>/<role>`:

- Every session reads it in its next prompt, as it does a low-memory alert.
- No desktop notification appears for a role. A person who has not opened cabildo is not
  interrupted.
- The level is `warn`, and `crit` after an hour.
- It clears when a session holds the role again.

The same watch covers the daemon. If the keep, poke or feeds pass raises on 3 passes in a row, the
condition `daemon-loop:<name>` is raised with the error. One clean pass clears it.

The advice in the alert names the usual causes: the load is over the number of cores, the role
started 3 times in the last hour, the start fails, or the daemon runs older code than the
database.

## Reload the daemon on new code

When a newer cabildo is installed, the daemon reloads itself: it takes no new intent, waits for the
running ones, then starts again on the new code. This is what `cabildo service reload` does, so a
schema change does not leave the daemon stuck on the old code. The daemon logs `upgrade: newer
code is installed`.

## Give a role a goal

Set `goal` to say what a holder of the role pursues. A session reads it first, so you do not type
"continue" and the goal again.

```toml
[roles.pm]
text = "Owns needs and priorities. Writes no code."
goal = "Keep every need in product/needs ranked, and no need without a proof older than a week."
```

The three text fields have one job each:

- `text`: what the role is. Other agents read it in `roles`.
- `goal`: what its holder pursues. Every new session of the role reads it.
- `prompt`: said once, when the daemon starts a new session.

A session reads the goal in these places:

- The first message of a session that `autostart` starts new, before the `prompt`.
- The handoff of a session that takes the role after `/clear`.
- The first message of a session that `restart` starts.

A goal is one line of at most 600 characters. For a longer one, write "Follow
docs/pm-checklist.md" and keep the checklist in the repo. A role with `per` can use `{project}`
(or the name `per` gives) in its goal. The bare role name has no goal for it.

Set `goal` in the repo's `.cabildo/config.toml`, so it is reviewed like `text`.

## Give a role a current goal

The `goal` above is what a role is for, and it is never done. A current goal is one job for one
role: what to get done and how to tell it is done. A person sets it from the command line.

```bash
cabildo goal set pm "Rank every need in product/needs" --done-when "prodc lint exits 0"
cabildo goal list
cabildo goal drop pm --reason "not now"
```

- A role has one current goal. Setting a new one drops the old one.
- `--done-when` is required: a command, a test id or a fact that a reader can check. cabildo
  never runs it.
- The goal belongs to the role, not the session. It stays after `/clear` and `restart`.
- A role that is not in `[roles]` is refused, so a typo does not leave a goal nobody holds.

A session reads the current goal in the handoff after `/clear` or `restart`, and in the first
message of a session that `autostart` starts new. The handoff line "Your last goal there" is now
"The last thing you typed there", so the word goal has one meaning.

## Restart a session

Use `restart` to end a session and start a new one with the same role, in the same folder, with
an empty conversation. The new session reads a handoff as its first message. Use it when a
session's context is full.

A role must allow it, in `[roles]`:

```toml
[roles.pm]
restart = ["self"]          # the session restarts itself

[roles.lead]
restart = ["self", "pm"]    # itself, and any session that holds pm
```

- `"self"`: a session of this role restarts its own session.
- A role name: a session of this role restarts a session that holds that role.
- `"*"`: a session of this role restarts a session of any other role in the project.

To restart yourself, write in `note` what the next session does first, call `restart`, and end
your turn:

```text
restart(note="Finish the export plan, then ask backend about the schema.")
```

To restart another session, pass its session id, handle or role:

```text
restart(target="pm")
```

The session ends within a few seconds. The new session starts after the old Claude process
exits, 40 seconds at most. Its first message has your last goal in the old session, the last
thing it said, your `note`, and the role's `prompt`.

Rules:

- Only a session that cabildo hosts can be restarted (one started by `sibling_start`, `cabildo
  attach` or `autostart`). cabildo cannot close a terminal it does not own.
- The target must hold a role and be in the caller's project.
- A role restarts at most 3 times an hour.
- Each restart is a row in the `restarts` table: who asked, which session, the note, and whether
  it is `done` or `failed`.
- While a restart runs, `autostart` does not start a second session for the role.

## Finish an issue and start the next

A session ends in one of two ways when its work is done. Both are tools the session calls itself,
after it writes up what it did (logs, documents, notes).

- `end_session()` ends the session with no replacement. About 3 seconds later cabildo closes its
  terminal (when cabildo hosts the session) or sends SIGTERM to Claude (when it does not). Finish
  your turn first: say what you did and what is parked.
- `restart(note="...")` ends the session and starts a new one with the same role, in the same
  folder, with an empty conversation and a handoff. The role must allow it with
  `restart = ["self"]`. Only a session that cabildo hosts can restart.

To have an engineer take one issue after another:

```toml
[roles.engineer]
text = "Takes one ready issue, finishes it with a test, writes up the result."
goal = "Take the next ready issue: run `prodc issue next`."
restart = ["self"]
```

The engineer finishes an issue, writes up the result, and calls `restart(note="next: the next
ready issue")`. The new session reads the `goal` and starts the next issue with a clean context.
If you want no replacement, the engineer calls `end_session()`. With `[roles] autostart = true`
and a `keep`, the daemon then starts one, so `end_session` and a `keep` above 0 together replace
the session. The result of `end_session` has a `warning` when that applies.

## Open a role when the workspace starts

After a restart or a crash, the workspace shows your sessions as ○ and reopens only the main one.
Set `open = true` on a role to have the workspace resume it by itself.

```toml
[roles.pm]
text = "Owns needs and priorities."
max = 1
open = true
```

What happens:

1. The workspace starts and finishes its first scan.
2. Every 20 seconds it takes the next role that sets `open` and has no live holder.
3. It resumes the role's last conversation in a pane (`claude --resume`), so the history and the
   role come back. The pane does not take the keys.

Rules:

- One role per 20 seconds, and none while the load average is over the number of cores.
- A role with a live holder is not opened. `max` still applies, because the role comes back with
  the conversation.
- A role with no conversation to resume is reported in a notice. Nothing new starts.
- A role with `per` is skipped: the workspace cannot know which values to open.
- It looks at every project of the registry, not only the folder the workspace runs in.
- `open` is for the workspace. The daemon starts roles with `[roles] autostart` and `keep`.
- A role with `keep` and `open = true` is on screen when you open the workspace. The daemon runs
  the role in the session host, and the workspace opens a pane that attaches to that session. Close
  the pane with `x` and the session ends, so the daemon starts the role again.

## Poke a quiet holder

A holder that has nothing to do stays quiet. Set `poke` to have the daemon wake it, only when
something waits for it.

```toml
[roles.pm]
poke = "6h"            # "30m", "6h" or "1d"; at least 1 hour
```

Each pass, the daemon builds a digest for each session that holds the role, runs, and has been
quiet for `poke`. The digest counts four things:

- Unread messages older than 5 minutes (a question for the role is counted on its own).
- Open questions for the role. Only the first holder gets this line.
- Claims the session has held for 6 hours or more.
- Requests (intents) of the session that are pending or running for an hour or more.

If one count is above 0, the daemon sends the digest as a direct message, and the message wakes the
session. If all four are 0, nothing is sent. The text asks the session to do nothing and say
nothing when none of it is its own.

A wake after an hour of quiet costs a cold turn: the whole context is written to the cache again
(110k to 160k tokens in the last 30 days on this machine). So the limits are strict:

- At most one poke per interval, and the interval is at least 1 hour. For a holder that runs
  `opus` it is at least 4 hours.
- Nothing when the load average is over the number of cores, when the CPU throttles for heat, or
  inside a `[health] protected` window.
- The last poke is read from the messages, so a restart of the daemon does not poke again.

The workspace does not stop an idle session that holds a role (`stop_idle_hours`).

## See who holds each role

Call the `roles` tool. It answers for your project and starts nothing.

```text
alpha:
  pm 1/1 · keep 1 · held by @ana
  backend 1/3 · keep 2 · 1 short · held by @bo
  docs 0 · last: @cy
```

- `1/3` is the live holders and `max`. A role with no `max` shows only the count.
- `short` is how many `keep` wants that are not running.
- `model opus` is the role's preferred model. A holder that runs another model shows as
  `@bo (claude-sonnet-5-5, wants opus)`. A session whose model is not known is never marked.
- `over the limit` shows when a person tagged a session into a full role.
- `last` is the latest holder that is not running. Continue that conversation to fill the role.
- Counts are for this machine.

`standup` lists the same lines for each project with a live session. The VS Code side bar has a
Roles section with the same counts. Each agent's row there ends with a chip for every role it
holds.

In the terminal workspace (`cabildo workspace`) each agent on the bus has a fourth line: a chip
for every role it holds, or a dim `no role`. A role whose preferred model the agent does
not run shows in red as `pm wants opus`. An agent that is not on the bus has no such line.

## Start a session for a role

`sibling_start(role="reviewer", model="fable")` starts a Claude that takes the role when it
starts. A role from `[roles]` that is full refuses the start. A sibling does not inherit the
caller's role.

`route(goal)` uses the same call. When the goal names one role of the chosen project:

- A live holder of the role gets the goal as a `send`.
- With no holder, the answer is `sibling_start` with the role, its `model` and its `prompt` from
  `[roles]`. `prompt` goes before the goal.

`route` changes nothing. Make the call it names.

## Take a role

1. Call `set_role("product")` inside the session. The result returns the description. For a role
   listed in `[roles]` it also tags the conversation, so the role stays when you continue it.
2. Or start the session with `CABILDO_ROLE=product` in its environment. The SessionStart banner
   then shows the description.

A role that may act on other sessions (its `restart` lists a role or `*`) is not for an agent to
take. `set_role`, `sibling_start(role=...)` and `sessions_tag` refuse it. The keep supervisor,
`restart`, and a person who tags the session give it. This stops a session from taking `pm` to
restart the others.

`sibling_start` also refuses `permission_mode="bypassPermissions"`. A person starts a session
that runs every tool without a prompt.

## Set the permission mode of a role

Set `permission_mode` on a role, and every session that cabildo starts with that role gets
`--permission-mode <mode>`:

```toml
[roles.backend]
permission_mode = "auto"
```

- `sibling_start(role=...)`, `sessions_create(role=...)`, a kept role, `restart`, a resume, a wake, the workspace (a pane that runs Claude itself too) and `request spawn` use the mode of the role. A resume uses the mode of the first role with a mode that the conversation holds.
- The `permission_mode` the caller of `sibling_start` passes is ignored when the role has one.
- `bypassPermissions` is never accepted, in the config or from a caller.
- A role with no `permission_mode` keeps the mode the caller passed. Else the project default applies: `[spawn] permission_mode` in the repo's `.cabildo/config.toml`, then in the machine config. Else Claude's own default.
- A `--permission-mode` that a person writes in the workspace launch config beats the project default, and the role's mode beats it.
- A person can still change the mode inside the session with Shift+Tab.

## Take a role by tag

A tag holds a role when its name is a key in `[roles]`. Tag the session `pm` and it holds `pm`.
A tag with no `[roles]` entry, such as `wip`, is an ordinary tag.

1. Add `pm = "..."` to `[roles]`.
2. Tag the session `pm` with the `sessions_tag` tool.
3. Remove the tag to give up the role.

A session can hold several roles: the one from `set_role` plus every tag that names a role.
A tag follows the conversation when it continues under a new session id, so the role does too.
`whoami` and `list_agents` show all held roles in `roles`. The session banner shows the text of a
role held by tag at the next session start.

Tags are local to the machine. A paired machine sees only the role from `set_role`.

## Ask a role a question

1. Ask with `send_to_role("backend", "Can the export run offline?", question=True)`. It returns the
   question guid.
2. Every session holding `backend` sees the question in `inbox`, with a `question` field.
3. A holder answers with `send("Yes, since v0.9", reply_to="<guid>")`. The answer is a direct
   message to the asker.
4. The first answer removes the question from the other holders' inboxes.
5. Call `questions` to list what you asked and what waits for your role.

Without `question=True`, `send_to_role` sends one direct message to each holder.

When nobody holds the role, `send_to_role` still answers `ok`, and adds a `warning`. A question
also returns `holders`, the number of sessions that hold the role now. The warning says whether
the role is in `[roles]`: a name that is not there is often a typo. A question to an empty role
waits until a session takes the role. A message to an empty role is not sent.

## Declare who to ask for each question type

A role can declare which other role to contact for each kind of question. Add an `[ask]` sub-table
under the role:

```toml
[roles.on-call.ask]
product  = "What to build next or whether to change scope"
backend  = "Database schema, API contracts, and performance"
person   = "Whether to block the release for this incident"
```

Each key is a role name from `[roles]`, or the reserved word `person` (meaning: ask the human).
Each value is a one-line description of the question type (at most 80 characters).

cabildo shows this table when the session starts, in the handoff after `/clear` or a restart, and
in each poke digest, so the holder always knows where to route a question without reading the whole
config.

`who_knows` checks this table first: if any `about` line matches the words in your question, that
route appears at the top of the results.

`cabildo roles` and `cabildo doctor` report any key that is not a declared role and not `person`.

A session whose role names roles here, and not `person`, cannot use `AskUserQuestion`. The
refusal tells it to use `send_to_role`. A session that another agent started cannot use it either,
and is told to `send` to its creator. A question written as plain text at the end of a turn is not
caught: no hook reports it. Permission prompts are not changed.

A role may have at most 8 entries. Extras are dropped with a log warning.

The machine config may add or override entries: a key in the machine's `[ask]` table replaces the
repo's entry for the same key.

## Rules

- Only a session that holds the role can answer. `send` refuses other `reply_to` calls.
- With no holder, the question waits. A session that takes the role later sees it.
- A question reaches sessions of the same project name only, including on a paired machine. `[lan] exclude` withholds it like a project channel.
- An answer goes to the asker. `send` refuses `reply_to` with another `to` or a `topic`.
- Role names compare with spaces trimmed and ASCII letters lowercased.
- The question stays addressed to the role, not to the session that held it.
- Open or answered is derived from the messages. Two answers are both kept; the earliest counts.
- A tag matches a role by `lower(trim(tag))`, the same way role names compare.
- A role is a label. The only tool cabildo blocks for one is `AskUserQuestion`, as above.
- Both machines must run this version to sync questions over LAN or WAN.
