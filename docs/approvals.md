# Approvals

Use this page to see which tool calls cabildo stops for a person, and how to change the mode.

An agent that asks "go ahead?" may be right or wrong about what its action is. cabildo does not
read what the agent says. The PreToolUse hook reads the tool call (the shell command, the MCP tool
name, the file path) and, when it is one of the kinds below, answers `ask`. Claude Code then shows
its own permission prompt, and only a person at the terminal (or `cabildo attach <id>`) answers it.

## Kinds that need a person

| Kind | Examples |
| --- | --- |
| `spend` | `vastai create`, `hcloud server create`, `modal deploy` |
| `production` | `terraform apply`, `kubectl apply`, `docker push`, `twine upload`, `npm publish`, `ci_play` |
| `delete_data` | `rm -r` outside the working folder and the temp folder, SQL `DROP`, `TRUNCATE`, `DELETE FROM`, `git push --delete` |
| `message_person` | Gmail `send_message`, `reply`, `forward`; WhatsApp `wa_send_*`; calendar `create_event` |
| `package_removal` | `apt remove`, `purge`, `autoremove` |
| `policy` | a write to `.cabildo/config.toml`, `.claude/settings*.json` or `.githooks/`, by an edit tool or by a shell command (`sed -i`, `>`, `>>`, `tee`, `cp`, `mv`, `rm`, `dd of=`) |

A push through the gate (`request(action="push")`) is not in the list. Force-push and `--no-verify`
are denied by the git guard, as before.

The match uses the command and its first two words, so `git commit -m "terraform apply"` and
`terraform plan` pass. A command run through `uv run` or `bash -c` is not matched. The same
holds for a script that writes a policy file: the hook sees the command, not the script.

## Set the mode

```toml
[approvals]
guard = "ask"    # "ask" (default), "log" or "off"
```

- `ask`: show the permission prompt.
- `log`: only write an `approval_guard` event to the hook metrics. Use it to see what would stop.
- `off`: do nothing.

The hook sees the `mcp__` tools in the table (Gmail, WhatsApp, calendar, `ci_play`) only when its
matcher lists them. Run `cabildo install` again after an upgrade to refresh the hooks.

## When no person answers

In a run with nobody at the terminal (`claude -p`, a timer), Claude Code does not show the prompt.
It refuses the tool call and shows the agent the reason. The agent then stops or asks. So an
unattended run cannot spend, deploy, delete or message a person.

Claude Code's docs do not say how a hook `ask` behaves under `bypassPermissions`. Do not rely on
this guard in that mode.
