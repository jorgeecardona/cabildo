---
title: Drop the unused in_use and prompt_waits tables
status: open
area: backend
owner: null
filed: 2026-12-31
needs:
  - LIFE-1
scope: S
verify: test
---

The tables are no longer read or written (6841b18). `lifetime_store.import_in_use` still reads `in_use`.

Do this after the processes that use the database are restarted: a process older than 6841b18 still uses them.

1. Drop both tables and remove `import_in_use`.
2. Raise `SCHEMA_VERSION` and `SCHEMA_MIN_READER` in `store.py`; add the fingerprint to `tests/test_schema_version.py`.
3. Remove the line from "Left to do" in `docs/lifetimes.md`.