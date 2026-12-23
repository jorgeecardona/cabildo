---
title: A grant decision does not check the grant's current status
status: done
area: backend
owner: backend
filed: 2026-12-23
scope: S
verify: test
fixed_in: tests/test_mcp_tools.py::test_a_decided_grant_is_not_decided_again
---

Seen (code read on origin/main, not reproduced):
- `store.decide_grant` runs `UPDATE grants SET status=... WHERE id=?`: no check of the old status.
- `mcp_server._decide` checks only that the caller is an approver. So a denied or revoked grant can be set to granted, and a second decision overwrites the first.
- `grant_prompt.decide` checks `status == "requested"` and then writes: two steps, so a decision made in between is overwritten.

To decide first: which changes are allowed. Proposed: requested -> granted or denied; granted -> revoked. Check whether an approver is meant to grant a denied request.

Proposed fix: write the allowed-status table, put a SQLite store behind `musil.machine.Machine` (musil >= 0.36.21): `load()` and `compare_and_set()` with `WHERE id=? AND status=?`. The musil model and the SQL write then use the same actions. This makes musil a runtime dependency of cabildo (it has no dependencies of its own). PaaS does this in `paas/api/db/service_status.py`.

Other status writes without a check in the UPDATE, for later: `restarts` (store.py:1030), ending a session (store.py:1474).

Done when: a test shows that a second decision on a decided grant is refused and the first one stays.
