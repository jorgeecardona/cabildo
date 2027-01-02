"""siblings.py: start another Claude next to the calling one, in the session host.

A sibling is an interactive Claude the host owns. The agent that starts it can give it a first
prompt, type to it later, and list the siblings it started. A person can attach to one with
``cabildo attach``. Two limits stop a runaway chain: a cap on the siblings agents have started,
and the depth limit of the creation tree (``creation_store``).
"""

from __future__ import annotations

import os
import shutil
import uuid
from collections.abc import Mapping

from . import config, creation_store, finishing, host, host_client, store
from .context import git_project

CLAUDE = "claude"  # the CLI a sibling runs; tests point this at a stand-in
MAX_SIBLINGS = 4  # the default of ``[spawn].max_siblings``: for each project
MAX_DEPTH = 2  # a sibling may start one more level, not a third
DEPTH_VAR = "CABILDO_SIBLING_DEPTH"
ROLE_VAR = "CABILDO_ROLE"  # the SessionStart hook gives the new session this role
PARENT_VAR = "CABILDO_PARENT"  # who to tell when that hook cannot give it


class SiblingError(Exception):
    """The sibling cannot be started or reached. The message says why."""


def _project_of(session_id: str) -> str:
    """The project name of a bus session, or "" when it is not on the bus."""
    with store.connect() as conn:
        row = store.get_session(conn, session_id)
    return store.role_key(row["project_name"] or "") if row else ""


def depth(env: Mapping[str, str] | None = None) -> int:
    """How many siblings deep the calling Claude is: 0 for one a person started."""
    raw = (os.environ if env is None else env).get(DEPTH_VAR, "0")
    return int(raw) if raw.isdigit() else 0


def _level(parent_id: str) -> int:
    """How deep the creator is. One that an older cabildo started has no creator stored: its
    environment says how deep it is.
    """
    with store.connect() as conn:
        stored = creation_store.depth(conn, parent_id)
        known = creation_store.creator_of(conn, creation_store.as_creator(parent_id))
    return stored if known else max(stored, depth())


def brief(parent_id: str, parent_handle: str, prompt: str, *, keep: bool = False) -> str:
    """The first message of a sibling: who started it and how to answer, then the task."""
    who = f"{parent_handle} (session {parent_id})" if parent_handle else f"session {parent_id}"
    ends = (
        ""
        if keep
        else (
            " cabildo ends this session once they have read your answer and you are idle. "
            "Put a ? in a message that needs their reply."
        )
    )
    return (
        f"You were started by {who} with cabildo. Answer them with the cabildo `send` tool, "
        f"to that session id, when you have a result or a question.{ends}\n\n{prompt}"
    )


def _role_keeps(role: str, cwd: str) -> bool:
    """Whether ``role`` is declared with ``keep``: the only way an agent's child is kept."""
    spec = config.role_specs(cwd, git_project(cwd)[1]).get(role) if role else None
    return bool(spec and spec.keep > 0)


def start(
    *,
    parent_id: str,
    parent_handle: str = "",
    prompt: str = "",
    cwd: str = "",
    permission_mode: str = "",
    model: str = "",
    role: str = "",
    keep: bool = False,
) -> host.Record:
    """Start a sibling in ``cwd`` (default: the caller's folder) and return its record.

    ``model`` is passed to Claude as ``--model``. ``role`` is the role the sibling takes at
    session start. A sibling never inherits the caller's role. Cabildo ends the sibling when its
    job is done, when the caller has no session, or when it has been idle for hours with no open
    question (``finishing``). ``keep`` is ignored: only a person, or a ``role`` that
    ``[roles]`` declares with ``keep``, keeps a session (LIFE-7).

    Raises:
        SiblingError: when a limit is reached, the folder is missing, or the host refuses.
    """
    level = _level(parent_id) + 1
    if level > MAX_DEPTH:
        raise SiblingError(f"sibling depth {level} is over the limit ({MAX_DEPTH})")
    where = os.path.abspath(cwd or os.getcwd())
    if not os.path.isdir(where):
        raise SiblingError(f"no such directory: {where}")
    cap = config.max_siblings()
    if cap:
        project = _project_of(parent_id)
        live = [
            r for r in host_client.list_sessions() if r.parent and _project_of(r.parent) == project
        ]
        if len(live) >= cap:
            raise SiblingError(
                f"your project is at the {cap}-sibling cap; {len(live)} still running. "
                "A person can raise it with [spawn] max_siblings in ~/.cabildo/config.toml "
                "(0 is no limit)"
            )
    child = str(uuid.uuid4())
    command = [shutil.which(CLAUDE) or CLAUDE, "--session-id", child]
    if permission_mode:
        command += ["--permission-mode", permission_mode]
    if model.strip():
        command += ["--model", model.strip()]
    if prompt.strip():
        command.append(
            brief(parent_id, parent_handle, prompt.strip(), keep=_role_keeps(role.strip(), where))
        )
    env = host_client.clean_env()
    for old in (ROLE_VAR, PARENT_VAR, DEPTH_VAR, finishing.ENDS_VAR):
        env.pop(old, None)  # the creation tree says these; an older cabildo set them
    if role.strip():
        env[ROLE_VAR] = role.strip()
    kept = _role_keeps(role.strip(), where)
    with store.connect() as conn:
        creation_store.create(conn, parent_id, child, keep=kept)
    try:
        return host_client.start_session(command, cwd=where, env=env, parent=parent_id)
    except host_client.ClientError as exc:
        with store.connect() as conn:
            creation_store.forget(conn, child)
        raise SiblingError(str(exc)) from exc


def send(host_id: str, text: str, *, submit: bool = True) -> None:
    """Type ``text`` into a sibling and press Enter (unless ``submit`` is false).

    Raises:
        SiblingError: when the host has no such session.
    """
    try:
        host_client.send_input(host_id, text, submit=submit)
    except host_client.ClientError as exc:
        raise SiblingError(str(exc)) from exc
