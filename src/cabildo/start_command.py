"""start_command.py: the ``claude`` command line of every session cabildo starts.

Siblings, kept roles, restarts and wakes go through ``host_client.start_session``; ``request
spawn`` and ``sessions_create`` run Claude headless. All of them build their command here.
"""

from __future__ import annotations

import os
from collections.abc import Sequence

from . import config

_SERVER = "mcp__cabildo__"

#: cabildo tools a started session may call without a permission prompt.
ALLOWED = (
    "about", "branches", "ci_log", "ci_pipelines", "ci_status", "ci_variables", "ci_wait",
    "claim", "claims", "clipboard_copy", "conditions", "directory", "end_session", "gate_topic",
    "get_message", "grants", "help", "history", "hours", "inbox", "intent_bump", "intent_wait",
    "intents", "join_topic", "jupyter_cells", "jupyter_delete_cell", "jupyter_edit_cell",
    "jupyter_insert_cell", "jupyter_interrupt", "jupyter_list", "jupyter_open", "jupyter_pause",
    "jupyter_stop", "leave_topic", "list_agents", "list_topics", "note_add", "note_done",
    "note_park", "notes", "peers", "questions", "read", "read_decisions", "read_minutes",
    "record_decision", "record_minutes", "release", "request", "request_access", "restart",
    "role_tool_wait", "role_tools", "roles", "route", "send", "send_to_role", "sessions_create",
    "sessions_focus", "sessions_list", "sessions_move", "sessions_read", "sessions_rename",
    "sessions_tag", "sessions_trash", "set_handle", "set_role", "sibling_start", "siblings",
    "standup", "url_wait", "version", "who_knows", "whoami",
)  # fmt: skip

#: cabildo tools that still ask a person: they run code, change CI or its secrets, give access,
#: or type into or end another session.
PROMPTED = (
    "ci_play", "ci_retry", "ci_run", "ci_variable_delete", "ci_variable_set", "deny", "grant",
    "host_stop", "jupyter_restart", "jupyter_run", "jupyter_run_cell", "jupyter_start", "revoke",
    "role_tool", "sibling_kill", "sibling_send",
)  # fmt: skip

#: Tools of the cabildo-push mod: a direct message and its reply.
_MOD_TOOLS = ("mcp__cabildo-push__cabildo_ask", "mcp__cabildo-push__cabildo_reply")

ALLOWED_TOOLS = (*(_SERVER + name for name in ALLOWED), *_MOD_TOOLS)

#: ``claude <word>`` forms that start no session.
_SUBCOMMANDS = frozenset({"attach", "mcp", "config", "plugin", "update", "doctor", "agents"})


def _claude_at(argv: Sequence[str]) -> int | None:
    """Where the ``claude`` executable is in ``argv`` (also behind ``env K=V``), else None."""
    for i, word in enumerate(argv):
        if os.path.basename(word) == "claude":
            return i
        if not (i == 0 and os.path.basename(word) == "env") and "=" not in word:
            return None
    return None


def _without_mode(argv: list[str], at: int) -> list[str]:
    """``argv`` without the ``--permission-mode`` flags of the Claude command at ``at``."""
    out = argv[: at + 1]
    rest = iter(argv[at + 1 :])
    for word in rest:
        if word == "--permission-mode":
            next(rest, None)
        elif not word.startswith("--permission-mode="):
            out.append(word)
    return out


def _session_at(argv: Sequence[str]) -> int | None:
    """Where ``claude`` is in ``argv`` when the command starts a session, else None."""
    at = _claude_at(argv)
    if at is None or (argv[at + 1 : at + 2] and argv[at + 1] in _SUBCOMMANDS):
        return None
    return at


def _mode_flags(
    out: list[str], at: int, *, default_mode: str, role_mode: str, cwd: str
) -> list[str]:
    """The ``--permission-mode`` flags to add to ``out``, and the flag removed from it if the
    role's mode replaces one. ``out`` changes in place.
    """
    if role_mode:
        out[:] = _without_mode(out, at)
    mode = role_mode or config.spawn_permission_mode(cwd) or default_mode
    if mode and not any(w.split("=")[0] == "--permission-mode" for w in out):
        return ["--permission-mode", mode]
    return []


def with_mode(
    argv: Sequence[str], *, role_mode: str = "", default_mode: str = "", cwd: str = ""
) -> list[str]:
    """``argv`` with only the permission mode set, by the rule of ``command`` (ROLES-16).

    For a start that does not go through the session host, such as a pane of the workspace.
    """
    out = list(argv)
    at = _session_at(out)
    if at is not None:
        out[at + 1 : at + 1] = _mode_flags(
            out, at, default_mode=default_mode, role_mode=role_mode, cwd=cwd
        )
    return out


def command(
    argv: Sequence[str], *, default_mode: str = "", role_mode: str = "", cwd: str = ""
) -> list[str]:
    """``argv`` with cabildo's own tools pre-approved and the permission mode set.

    ``role_mode`` is the ``permission_mode`` of the session's role: it replaces any
    ``--permission-mode`` in ``argv``, so the caller cannot widen it (ROLES-16). Without it, the
    mode is ``[spawn] permission_mode`` of the project in ``cwd``, else of the machine, else
    ``default_mode``, else none, and a ``--permission-mode`` already in ``argv`` wins. A command
    that does not start a Claude session is returned unchanged.
    """
    out = list(argv)
    at = _session_at(out)
    if at is None:
        return out
    # One ``=`` word: ``--allowedTools`` takes many values and would take the prompt too.
    flags = [f"--allowedTools={','.join(ALLOWED_TOOLS)}"]
    flags += _mode_flags(out, at, default_mode=default_mode, role_mode=role_mode, cwd=cwd)
    out[at + 1 : at + 1] = flags
    return out
