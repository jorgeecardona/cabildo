# Intent queue

The intent queue holds push and spawn requests waiting to run. At most `max_gates` pushes run
at once; the rest wait in order. Priority and aging control that order.

## Priority

Each intent has a priority level: `urgent`, `high`, `normal` (default), or `low`. The daemon
picks the highest-priority pending intent first. Within the same priority, older intents go first.

Aging prevents starvation. An intent that has waited longer than `aging_s` (default: 1800 s for
push intents) moves up by one level at most. For example, a `normal` push that has waited 30
minutes competes with `high` pushes.

## Setting priority when you push

Pass `priority` in the `request` params:

```python
request(action="push", params={"cwd": "/path/to/repo", "priority": "high"})
```

Valid values: `urgent`, `high`, `normal`, `low`. Omit it to get `normal`.

An agent can set at most `high`. Only a person (the `human:jorge` session) can set `urgent`.

## Raising priority after the fact

Use `intent_bump` in the MCP tools, or `cabildo intent bump` at the terminal.

```bash
cabildo intent bump 1234 --priority urgent
```

The `--priority` flag accepts `urgent`, `high`, `normal`, `low`. Default is `high`.

Only a person can bump to `urgent`; agents can bump to `high` or lower.

## Viewing the queue

```bash
cabildo queue
```

This lists every pending and running intent with its lane, priority, position in the queue, and an
estimated wait time (ETA) when one is available.

The `intents` MCP tool also returns position and ETA for pending intents.

## Configuration

Set per-queue aging in `~/.cabildo/config.toml`:

```toml
[queues.push]
aging_s = 1800  # seconds before a pending push ages up one priority level
```

The gate limit (`max_gates`) is set under `[push]`:

```toml
[push]
max_gates = 2  # at most 2 pushes run at once
```
