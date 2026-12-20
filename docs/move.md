# Move to a new machine

Copy your cabildo setup, conversations and history with `cabildo export` and `cabildo import`.

## Everything

1. On the new machine, install cabildo and stop its daemon:

```bash
systemctl --user stop cabildo-daemon.service
```

2. On the old machine, pipe the export into the new one:

```bash
cabildo export | ssh new-laptop cabildo import
```

3. On the new machine, start the daemon again:

```bash
systemctl --user start cabildo-daemon.service
```

Without ssh, write a file, copy it, and read it:

```bash
cabildo export --file cabildo.tar.gz
cabildo import --file cabildo.tar.gz
```

If ssh says `cabildo: command not found`, write its full path.

The export is large: 6 GB of transcripts give a 2 GB file in about 3 minutes.

## One project folder

Use this when the new machine already has the folder. `--chdir` names the folder on both sides.

```bash
cabildo --chdir ~/stuff/math export | ssh new-laptop 'cabildo --chdir ~/stuff/math import'
```

It moves the conversations of that folder and of the folders below it: transcripts, memory, prompt
history, titles, and their messages and sessions on the bus. It does not move the folder's files.
Copy those with git or `rsync`.

The two paths can differ. The conversations are moved to the folder you import into.

## What import does with what is there

- A file that is missing is added.
- A file that differs is left as it is and listed. `--force` replaces it.
- `chat.db`, prompt history and titles are merged: missing rows are added, none are changed.
  With `--force`, an export of everything replaces `chat.db` and `metrics.db`.

Run it again after an error: files that are already there are skipped.

## Keys

An export has no API keys or tokens. `--with-keys` adds them:

```bash
cabildo export --with-keys | ssh new-laptop cabildo import
```

Without it:

- `~/.config/cabildo` and `gitlab-token` are left out.
- Keys written out in `config.toml` and `cloud.json` are removed. `op://`, `env:` and `file:`
  references stay.
- `--force` never replaces your `config.toml` or `cloud.json` with a copy that had keys removed.

The LAN identity (`~/.cabildo/lan` and `lan.json`: node id, key, certificate, paired laptops) is
never exported, with or without `--with-keys`, and import skips it in an older export. A copy would
give two laptops one identity, and neither could pair or sync. The new laptop makes its own on
first use. Connect it again with `cabildo connect HOST`.

Transcripts, prompt history and bus messages are copied as they are. A key that was printed or
pasted in a conversation is in the export. Treat the file as a secret.

## What is in an export

| Moved | Where it is |
|---|---|
| Transcripts, subagents, tool results, memory | `~/.claude/projects` |
| Prompt history | `~/.claude/history.jsonl` |
| Sessions, messages, decisions, notes | `~/.cabildo/chat.db` |
| Hook timings | `~/.cabildo/metrics.db` |
| Settings, agenda, minutes | `~/.cabildo` |
| Titles, groups, tags | `~/.local/share/workspace` |

Not moved:

- The files of your projects, gate worktrees and browser profiles.
- Claude Code's own setup: `settings.json`, `CLAUDE.md`, skills, agents, output styles, plugins.
- `~/.claude/file-history` (the checkpoints `/rewind` uses) and `~/.claude/jobs`.
- Deleted conversations (the workspace trash).

## Paths that change

Claude Code files a transcript under the path of its folder. When the home folder or the project
folder has another path on the new machine, import renames the transcript folder and changes the
`cwd` in it and in `chat.db`. Text inside a conversation keeps the old paths.

Sessions arrive as ended. Resume one with `claude --resume` in its folder. A push or a spawn that
was still queued on the old machine is marked expired and does not run.

## Two setups on one machine

`--chdir` also takes a folder laid out like a home (it has `.cabildo/chat.db` or
`.claude/projects`):

```bash
cabildo --chdir ../old export | cabildo --chdir ../new import
```

`../new` must exist.
