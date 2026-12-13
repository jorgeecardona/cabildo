"""``guard_kinds``: the tool calls that only a person may allow, found from the call itself.

An agent that asks "go ahead?" in prose may be right or wrong about what the action is. This
module does not read what the agent says. It reads the tool call (a shell command, an MCP tool
name, a file path) and names the ``Kind`` of the action when it is one of the kinds in your
standing rules: spending money, changing production, deleting data, messaging a person, removing
packages, or changing the policy files. The PreToolUse hook then answers ``ask``, and Claude Code
shows its own permission prompt to the person at the terminal.

The table below is the rule. A pattern that is too wide stops an agent for nothing, so each entry
names a command and its subcommand, not a word anywhere in the line.

``[approvals] guard`` in the config sets the mode: ``"ask"`` (default) asks, ``"log"`` only writes
a metrics event, ``"off"`` does nothing.
"""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from . import guard


class Kind(StrEnum):
    """What a tool call does that a person decides. No config can lower these."""

    SPEND = "spend"
    PRODUCTION = "production"
    DELETE_DATA = "delete_data"
    MESSAGE_PERSON = "message_person"
    PACKAGE_REMOVAL = "package_removal"
    POLICY = "policy"


@dataclass(frozen=True)
class Match:
    """A tool call that needs a person: its kind and a short reason to show."""

    kind: Kind
    why: str

    @property
    def reason(self) -> str:
        """The text shown with the permission prompt."""
        return f"cabildo: {self.why} ({self.kind.value}). A person decides this, not an agent."


@dataclass(frozen=True)
class Command:
    """A shell command pattern: the program, its subcommands, and the kind."""

    program: str
    subcommands: frozenset[str]
    kind: Kind
    why: str


def _cmd(program: str, subs: str, kind: Kind, why: str) -> Command:
    return Command(program, frozenset(subs.split()), kind, why)


COMMANDS = (
    _cmd("vastai", "create launch start", Kind.SPEND, "starts a rented GPU instance"),
    _cmd("hcloud", "create", Kind.SPEND, "creates a Hetzner resource"),
    _cmd("modal", "deploy", Kind.SPEND, "deploys a Modal app"),
    _cmd("terraform", "apply destroy", Kind.PRODUCTION, "changes infrastructure"),
    _cmd("tofu", "apply destroy", Kind.PRODUCTION, "changes infrastructure"),
    _cmd("kubectl", "apply delete rollout", Kind.PRODUCTION, "changes a cluster"),
    _cmd("docker", "push", Kind.PRODUCTION, "publishes an image"),
    _cmd("twine", "upload", Kind.PRODUCTION, "publishes a package"),
    _cmd("npm", "publish", Kind.PRODUCTION, "publishes a package"),
    _cmd("cargo", "publish", Kind.PRODUCTION, "publishes a crate"),
    _cmd("apt", "remove purge autoremove", Kind.PACKAGE_REMOVAL, "removes packages"),
    _cmd("apt-get", "remove purge autoremove", Kind.PACKAGE_REMOVAL, "removes packages"),
)

SQL_PROGRAMS = frozenset({"psql", "sqlite3", "mysql"})
DESTRUCTIVE_SQL = re.compile(
    r"\b(drop\s+(table|database|schema)|truncate|delete\s+from)\b", re.IGNORECASE
)
WRAPPERS = frozenset({"sudo", "env", "nohup", "time", "command"})

#: MCP tools that send something to a person, by tool name. The PreToolUse matcher must cover
#: ``mcp__`` tools for these to be seen (see ``install.HOOKS``).
MESSAGE_TOOLS = re.compile(
    r"^mcp__(claude_ai_Gmail__(send_message|reply|forward)"
    r"|whatsapp__wa_send_(message|draft|file)"
    r"|claude_ai_Google_Calendar__(create_event|respond_to_event))$"
)
PRODUCTION_TOOLS = re.compile(
    r"^mcp__(cabildo__ci_(play|variable_set|variable_delete)|gitlab__play_pipeline_job)$"
)

#: Files that decide what agents may do. A change needs a person.
POLICY_FILES = (
    re.compile(r"(^|/)\.cabildo/config\.toml$"),
    re.compile(r"(^|/)\.claude/settings[^/]*\.json$"),
    re.compile(r"(^|/)\.githooks/"),
)
WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})
#: Programs that change every file named in their arguments.
CHANGES_ALL = frozenset({"tee", "truncate", "rm", "mv", "ln", "shred"})
#: Programs that change only the last file named (the destination).
CHANGES_LAST = frozenset({"cp", "install"})
#: A shell redirect and the word after it.
REDIRECT = re.compile(r"(?<![\d&])>{1,2}\s*['\"]?([^\s;&|<>'\"]+)")


def _program(argv: list[str]) -> tuple[str, list[str]]:
    """The program and its arguments, after ``sudo`` and similar wrappers and ``VAR=x`` words."""
    rest = list(argv)
    while rest and (rest[0] in WRAPPERS or re.fullmatch(r"[A-Za-z_]\w*=.*", rest[0])):
        rest.pop(0)
    if not rest:
        return "", []
    return os.path.basename(rest[0]), rest[1:]


def _words(args: list[str]) -> list[str]:
    """The first two words that are not flags: ``server create`` in ``hcloud server create``."""
    return [a for a in args if not a.startswith("-")][:2]


def _safe_roots(cwd: str) -> tuple[str, ...]:
    """Folders where ``rm -r`` needs no person: the working folder and the temp folders."""
    temp = (tempfile.gettempdir(), "/tmp")  # noqa: S108 - the folder agents are given
    return tuple(os.path.realpath(p) for p in (cwd, *temp))


def _removes_outside(args: list[str], cwd: str) -> str | None:
    """The first path that ``rm -r`` would delete outside the safe folders, or None."""
    flags = "".join(a.lstrip("-") for a in args if a.startswith("-") and not a.startswith("--"))
    recursive = "r" in flags.lower() or "--recursive" in args
    if not recursive:
        return None
    roots = _safe_roots(cwd)
    for target in (a for a in args if not a.startswith("-")):
        path = os.path.realpath(os.path.join(cwd, os.path.expanduser(target)))
        if not any(path == r or path.startswith(r + os.sep) for r in roots) or path == roots[0]:
            return target
    return None


def _is_policy_file(path: str, cwd: str) -> bool:
    """Whether ``path`` (as written in a command or a tool call) is a policy file."""
    full = str(Path(os.path.join(cwd, os.path.expanduser(path))))
    return any(p.search(full) for p in POLICY_FILES)


def _policy_target(argv: list[str], cwd: str) -> str | None:
    """The policy file a command writes: ``sed -i``, ``tee``, ``cp x file``, ``dd of=file``."""
    program, args = _program(argv)
    names = [a for a in args if not a.startswith("-")]
    if program in CHANGES_ALL:
        targets = names
    elif program in CHANGES_LAST:
        targets = names[-1:]
    elif program in ("sed", "perl") and any(re.fullmatch(r"-\w*i\w*(\.\w+)?", a) for a in args):
        targets = names
    elif program == "dd":
        targets = [a[3:] for a in args if a.startswith("of=")]
    else:
        return None
    return next((t for t in targets if _is_policy_file(t, cwd)), None)


def _classify_policy_write(command: str, cwd: str) -> Match | None:
    """The match for a shell command that writes a policy file, or None."""
    target = next((t for t in REDIRECT.findall(command) if _is_policy_file(t, cwd)), None)
    for argv in guard._argvs(command):
        target = target or _policy_target(argv, cwd)
    if target is None:
        return None
    return Match(Kind.POLICY, f"this command writes `{target}`, which sets what agents may do")


def _classify_argv(argv: list[str], cwd: str) -> Match | None:
    """The kind of one shell command, or None."""
    program, args = _program(argv)
    if not program:
        return None
    words = _words(args)
    sub = words[0] if words else ""
    for c in COMMANDS:
        if program == c.program and (hit := next((w for w in words if w in c.subcommands), "")):
            return Match(c.kind, f"`{program} {hit}` {c.why}")
    if program == "rm" and (target := _removes_outside(args, cwd)):
        return Match(Kind.DELETE_DATA, f"`rm -r {target}` deletes outside the working folder")
    if program in SQL_PROGRAMS and any(DESTRUCTIVE_SQL.search(a) for a in args):
        return Match(Kind.DELETE_DATA, f"`{program}` runs SQL that deletes data")
    if program == "git" and sub == "push" and any(a in ("--delete", "-d") for a in args):
        return Match(Kind.DELETE_DATA, "`git push --delete` removes a remote branch")
    return None


def classify(tool_name: str, tool_input: dict[str, Any], cwd: str = "") -> Match | None:
    """The kind of a tool call that needs a person, or None when no rule matches.

    Reads the call only: the command, the tool name or the path. It never reads a label that
    the agent gave to its own action.
    """
    where = cwd or os.getcwd()
    if tool_name == "Bash":
        command = tool_input.get("command") or ""
        if not isinstance(command, str):
            return None
        for argv in guard._argvs(command):
            if found := _classify_argv(argv, where):
                return found
        return _classify_policy_write(command, where)
    if MESSAGE_TOOLS.match(tool_name):
        return Match(Kind.MESSAGE_PERSON, f"`{tool_name}` sends something to a person")
    if PRODUCTION_TOOLS.match(tool_name):
        return Match(Kind.PRODUCTION, f"`{tool_name}` runs or changes a deploy")
    if tool_name in WRITE_TOOLS:
        path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
        if _is_policy_file(path, where):
            return Match(Kind.POLICY, f"`{path}` sets what agents may do")
    return None
