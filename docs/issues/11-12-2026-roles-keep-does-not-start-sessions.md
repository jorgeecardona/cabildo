---
title: A role's keep is only reported; no session is started to reach it
status: open
scope: M
owner: null
filed: 2026-12-11
area: daemon
verify: test
blocked_by: "#77 (the daemon supervises session hosts)"
fixed_in: null
---

A role in `[roles]` can say `keep = 1`. The `roles` tool, `standup` and the VS Code side bar show
how many sessions are short of it. Nothing starts a session to fill the gap.

## What is MEASURED
- `roles.report` computes `gap` as `keep` minus the live holders on this machine.
- `route(goal)` can start a sibling with the role, its `model` and its `prompt`, but only when a
  goal names the role.

## What is INFERRED
- The right action is often to continue the last conversation of the role (`roles.Row.last`),
  not to start a new one. That is a person's call today.

## Done when
- With `[roles] autostart = true` and a `keep` above the live holders, the daemon starts or
  continues a session for the role, as `jupyter.Supervisor.tick` does for a runner.
- It starts nothing when the load average is over the core count.
- A test with a stand-in session host shows the gap closed and no session started over `max`.

## Not done, on purpose
- **Tool limits by role** (a role that may not edit): the guard would have to enforce it, and a
  role is a label today.
- **Owned paths per role:** this repeats `claim`.
- **Wake rules per role:** they need the supervisor above.
- **Role tags over LAN and WAN:** tags are local to the machine, so `max` counts one machine.
- **A seat (role plus index):** a new noun that nobody needs yet.
