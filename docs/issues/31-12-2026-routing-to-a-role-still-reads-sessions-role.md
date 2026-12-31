---
title: Routing to a role still reads sessions.role
status: open
area: backend
owner: null
filed: 2026-12-31
needs:
  - LIFE-1
scope: S
verify: test
---

A role's `max` reads the role from the open session (`role_seats.py`, `store.role_holders`). Routing (`store.held_roles`, used by `agents_with_role`) still reads `sessions.role`, so a message can go to a session that does not count as a holder.

Make `held_roles` use the same rule, or record why routing differs. See "Left to do" in `docs/lifetimes.md`.