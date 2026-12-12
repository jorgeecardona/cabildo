---
title: A role is counted by project name, so a role of a parent folder is not shared with the repos below it
status: open
scope: L
owner: null
filed: 2026-12-12
area: roles
verify: test
blocked_by: null
fixed_in: null
---

Roles in `oss/.cabildo/config.toml` (a folder that holds many repos) are not seen by the repos
below it. Copying the block into each repo gives each repo its own count, so one `lead` can run
in every repo.

## What is MEASURED
- `store.role_holders` counts the holders of a role per project name.
- `config.load` reads the config of the git root of the session, not of a parent folder.
- The `git_project` docstring says a parent folder is not inherited on purpose.

## What is INFERRED
- The fix is to scope a role to the folder of the config that declares it: count the holders
  across every project under that folder, and let the repos below read it without a copy.
- That changes `role_holders` from a project name to a root path. It touches LAN sync and the
  visibility of questions.

## Done when
- A `lead` declared in `oss/.cabildo/config.toml` with `max = 1` refuses a second holder in any
  repo under `oss/`.
- A repo under `oss/` lists the role in `roles` with no copy in its own config.
- A test shows the count across two repos, and a repo outside the folder is not counted.

## Not done, on purpose
- **`path` on a role** (folders inside one repo) is a separate change, shipped with this issue's
  date. It does not need this one.
