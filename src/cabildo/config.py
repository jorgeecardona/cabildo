"""config.py: layered, read-only TOML settings.

Two optional files, both human-edited. cabildo never writes them: the package
is stdlib-only at runtime and the stdlib has a TOML reader (``tomllib``) but no
writer, so the JSON registry in ``cloud.json`` stays the one writable store.
This layer is for the dials a human sets by hand and wants to travel with a
repo.

Precedence, highest first:

    <tree_root>/.cabildo/config.toml   repo-local, beside the push gate
                                       (.cabildo/gate.sh); commit it to share a
                                       policy with everyone on the checkout
    ~/.cabildo/config.toml             this machine, all projects; a
                                       [project.<name>] section scopes keys to
                                       one repo
    {}                                 built-in defaults (each caller's own)

Merging is table by table, so a repo may set just ``[push]`` and inherit
``[watch]`` from the global file. Within the global file, a ``[project.<name>]``
section overrides the top-level tables for that one project.

Nothing here raises: a missing file is empty, and a malformed file is skipped
rather than taking down the guard or the CLI that reads it.

Recognised tables (``push``, ``destructive`` and ``watch`` are wired to behaviour
today; the rest are read generically and wired one call site at a time):

    [project] name = "..."                   # repo-local identity pin (git_project)
    [project.<name>] isolated = true         # global: catch-all gets no channel
    [grants]  approver = "human" | "project"  # who decides cross-project requests
    [link]    friends = [...], open = true    # mutual bus visibility (cloud.peers_visible)
    [push]        mode = "auto" | "manual"     # guard._deny_push
    [destructive] mode = "guard" | "off"        # guard._deny_destructive_git
    [trunk]   mode = "off" | "guard", names   # guard._deny_commit_on_trunk (opt-in)
    [watch]   topic, interval, tail         # cli.cmd_watch
    [uplink]  level = "none" | ...          # cloud
    [notify]  enabled, quiet_hours          # desktop / notify
    [push]    target, local_sync, cleanup_lanes   # actions.push (#20, #24)
    [push]    max_gates, gate_nice            # actions._gate_slot, global file only (#75)
    [spawn]   model, max_agents, max_depth   # request spawn
    [spawn]   max_siblings                   # siblings.start, for each project, global file only
    [spawn]   permission_mode                # start_command.command, global file only
    [project.<name>.feeds.<feed>]  role, kind, urgent, every, dedupe, per_day, + kind options   # config.feeds, global only
    [roles.<role>.tools.<tool>]    text, model+prompt | command, params, callers, confirm, timeout, per_day, usd_per_day   # config.role_tools, global only
    [record]  messages = true                # config.record_messages (daemon ingest)
    [roles]   <name> = "responsibilities"    # config.roles (agent-card roster)
    [roles.<name>]  text, goal, max, keep, model, prompt, path, poke, per   # config.role_specs
    [workspace] spend, stop_idle_hours       # the workspace's spend row; idle Claudes
    [lifetime]  start_timeout_seconds, stuck_working_minutes, stuck_waiting_minutes   # config.lifetime
    [project.<name>.remote]  peers, token, bind, interval   # wan.py, global file only
    [browser.login.<site>]   origin, username, password, otp   # browser/credentials.py, global only
    [browser]                idle_release_seconds, wait_seconds  # browser/server.py, global only
    [health]                 presence, protected, remind      # health.py, global only
    [browser.passkey]        vault                             # browser/passkeys.py, global only
"""

from __future__ import annotations

import logging as _logging
import re
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from . import store
from .context import git_project, tree_root

# Value the [watch] table can use to mean "this repo's own channel", resolved to
# proj:<name> at read time rather than hard-coding the name in every checkout.
WATCH_TOPIC_PROJECT = "project"


def _global_path() -> Path:
    """The machine-wide config, next to the bus DB and honouring CABILDO_HOME."""
    return store.home() / "config.toml"


def _read(path: Path) -> dict[str, Any]:
    """Parse a TOML file into a dict. Missing or malformed reads as ``{}`` --
    config is advisory, and a typo in it must never break the tool that reads it.
    """
    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except (
        FileNotFoundError,
        NotADirectoryError,
        PermissionError,
        tomllib.TOMLDecodeError,
        OSError,
    ):
        return {}


def _deep_merge(base: dict[str, Any], over: dict[str, Any]) -> None:
    """Merge ``over`` into ``base`` in place: nested tables merge, leaves in
    ``over`` win. So a repo's [push] and a global [watch] coexist.
    """
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value


def _keep_machine_roles(machine: dict[str, Any], repo: dict[str, Any]) -> None:
    """Let a role that the repo writes as plain text keep what the machine set for it.

    ``[roles] pm = "text"`` in a repo is a string, and a string replaces a table when the layers
    merge, so ``keep`` and ``max`` set for that role in ``~/.cabildo/config.toml`` would be lost.
    The text becomes the ``text`` of the machine's table instead. ``repo`` is changed in place.
    """
    mine, theirs = machine.get("roles"), repo.get("roles")
    if not isinstance(mine, dict) or not isinstance(theirs, dict):
        return
    for name, value in list(theirs.items()):
        if isinstance(value, str) and isinstance(mine.get(name), dict):
            theirs[name] = {**mine[name], "text": value}


def parent_config(cwd: str | None) -> tuple[str, dict[str, Any]]:
    """The folder and the ``roles`` of the nearest ``.cabildo/config.toml`` above the repo of ``cwd``.

    The walk starts at the folder above ``tree_root(cwd)`` and stops at the first config file it
    finds, even when that file has no ``roles``. The machine config (``~/.cabildo/config.toml``) is
    not a parent. The folder is "" and the roles are empty when no parent has a config. Only roles
    given as text or as a table are returned, and ``autostart`` is left out: a parent turns it on
    for itself, not for the repos below it.
    """
    machine = _global_path().resolve()
    for folder in Path(tree_root(cwd)).parents:
        path = folder / ".cabildo" / "config.toml"
        if not path.is_file() or path.resolve() == machine:
            continue
        node = _read(path).get("roles")
        roles = (
            {k: v for k, v in node.items() if k != "autostart" and isinstance(v, (str, dict))}
            if isinstance(node, dict)
            else {}
        )
        return str(folder), roles
    return "", {}


def load(cwd: str | None = None, project_name: str | None = None) -> dict[str, Any]:
    """The merged settings for the project containing ``cwd``.

    ``project_name`` may be passed to skip the git lookup (the guard already
    knows it); otherwise it is derived from ``cwd``. The ``[project]`` table of
    the global file is scoping, not a setting, so it never appears in the result.
    """
    glob = _read(_global_path())
    projects = glob.get("project")
    projects = projects if isinstance(projects, dict) else {}
    global_top = {k: v for k, v in glob.items() if k != "project"}

    if project_name is None:
        try:
            _, project_name = git_project(cwd)
        except Exception:
            project_name = None

    merged: dict[str, Any] = {}
    _deep_merge(merged, global_top)  # lowest precedence
    if project_name:
        section = projects.get(project_name.lower())
        if isinstance(section, dict):
            _deep_merge(merged, section)
    _, above = parent_config(cwd)  # the roles of a folder above the repo, below the repo itself
    if above:
        layer: dict[str, Any] = {"roles": above}
        _keep_machine_roles(merged, layer)
        _deep_merge(merged, layer)
    repo = _read(Path(tree_root(cwd)) / ".cabildo" / "config.toml")  # highest
    _keep_machine_roles(merged, repo)
    _deep_merge(merged, repo)
    return merged


def repo_project_name(tree_root: str | None) -> str | None:
    """``[project].name`` from the repo-local ``.cabildo/config.toml`` at
    ``tree_root``, lowered, or None.

    This is the repo's committed statement of its own identity, pinning the
    project name against the directory-basename guess (issue #26, leak #1: two
    repos sharing a folder name must not share a channel). It is read WITHOUT a
    git lookup -- a plain file read of one known path -- so ``git_project`` can
    consult it without recursing back through ``load()``, which itself calls
    ``git_project``. A missing or malformed file reads as "no pin".
    """
    if not tree_root:
        return None
    proj = _read(Path(tree_root) / ".cabildo" / "config.toml").get("project")
    if isinstance(proj, dict):
        name = proj.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip().lower()
    return None


def chat_room() -> str | None:
    """The chatroom every session joins at start: ``[chat] room`` in the machine-wide
    config, ``general`` by default. An empty string turns the auto-join off.
    """
    t = _read(_global_path()).get("chat")
    name = t.get("room", store.DEFAULT_TOPIC) if isinstance(t, dict) else store.DEFAULT_TOPIC
    return str(name or "").lstrip("#").strip() or None


def share_general() -> bool:
    """``[chat] share_general``: whether #general posts go to paired machines. Default False."""
    t = _read(_global_path()).get("chat")
    val = t.get("share_general", False) if isinstance(t, dict) else False
    return val is True or str(val).strip().lower() in ("1", "true", "yes", "on")


def project_isolated_setting(
    cwd: str | None = None, project_name: str | None = None
) -> bool | None:
    """``[project.<name>].isolated`` when the config says it, else None (not set).

    False is a choice too: it keeps a shared channel for a folder cabildo would otherwise treat
    as a catch-all (see ``context.is_catch_all``).
    """
    val = get(cwd, "isolated", project_name=project_name, default=None)
    if val is None:
        return None
    return val is True or str(val).strip().lower() in ("1", "true", "yes", "on")


def project_isolated(cwd: str | None = None, project_name: str | None = None) -> bool:
    """``[project.<name>].isolated`` for this project: default False.

    True marks a catch-all name (``self``, ``tmp``, a home dir) that must NOT get
    a shared ``proj:<name>`` channel -- agents there are isolated, DM-only (issue
    #26, leak #2: parent directories pooling unrelated agents into one room). Set
    in the machine-wide ``~/.cabildo/config.toml`` under ``[project.<name>]``.
    """
    val = get(cwd, "isolated", project_name=project_name, default=False)
    return val is True or str(val).strip().lower() in ("1", "true", "yes", "on")


def get(
    cwd: str | None = None,
    *path: str,
    default: Any = None,
    project_name: str | None = None,
) -> Any:
    """Walk the merged config by ``path`` (e.g. ``get(cwd, "push", "mode")``),
    returning ``default`` if any hop is missing or not a table.
    """
    node: Any = load(cwd, project_name)
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return default
        node = node[key]
    return node


def push_mode(cwd: str | None = None, project_name: str | None = None) -> str:
    """``[push].mode`` for this project: "manual" or the default "auto".

    An unknown value falls back to "auto" -- the safe policy, since "manual"
    turns the push guard off.
    """
    mode = str(get(cwd, "push", "mode", project_name=project_name, default="auto")).lower()
    return mode if mode in ("auto", "manual") else "auto"


def push_verify(cwd: str | None = None, project_name: str | None = None) -> bool:
    """``[push].verify``: whether the daemon's push push re-runs the repo's
    pre-push hook. Default False -- the daemon already ran ``.cabildo/gate.sh``
    immediately before, so re-verifying inside the push duplicates that work and,
    with a slow pre-push, times the push out (issue #14). Set true to keep the
    hook running on the daemon's push.
    """
    val = get(cwd, "push", "verify", project_name=project_name, default=False)
    return val is True or str(val).strip().lower() in ("1", "true", "yes", "on")


def push_rate(cwd: str | None = None, project_name: str | None = None) -> tuple[int, float]:
    """``[push].max_per_window`` pushes one session may land on one target within
    ``[push].window_minutes`` (defaults 10 and 30), as ``(count, seconds)``. A count of 0 turns
    the limit off. It stops a ``/loop`` that queues a push every iteration (#39).
    """

    def number(key: str, default: float) -> float:
        try:
            return float(get(cwd, "push", key, project_name=project_name, default=default))
        except (TypeError, ValueError):
            return default

    return int(number("max_per_window", 10)), max(1.0, number("window_minutes", 30.0)) * 60.0


def _global_push_number(key: str, default: int, low: int) -> int:
    """A whole number from ``[push]`` in the machine-wide file, at least ``low``."""
    val = _read(_global_path()).get("push", {})
    val = val.get(key) if isinstance(val, dict) else None
    if isinstance(val, int) and not isinstance(val, bool):
        return max(low, val)
    return default


def idle_end_hours() -> float:
    """``[spawn].idle_end_hours`` in the machine-wide file: after how many hours idle, with no
    open question, cabildo ends a session that an agent started (default 2; 0 turns it off).
    """
    val = _read(_global_path()).get("spawn", {})
    val = val.get("idle_end_hours") if isinstance(val, dict) else None
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return max(0.0, float(val))
    return 2.0


def max_siblings() -> int:
    """``[spawn].max_siblings`` in the machine-wide file: how many hosted sessions the agents of
    one project may have started at once (default 4; 0 is no limit). Projects do not share it.
    """
    val = _read(_global_path()).get("spawn", {})
    val = val.get("max_siblings") if isinstance(val, dict) else None
    if isinstance(val, int) and not isinstance(val, bool):
        return max(0, val)
    return 4


def spawn_permission_mode(cwd: str | None = None) -> str:
    """``[spawn].permission_mode``: the ``--permission-mode`` of every session cabildo starts
    that has no role mode. The project's ``.cabildo/config.toml`` in ``cwd`` wins over the
    machine-wide file. ``""`` (the default) leaves each way of starting as it was.
    """
    repo = _permission_mode(get(cwd, "spawn", "permission_mode")) if cwd else ""
    if repo:
        return repo
    val = _read(_global_path()).get("spawn", {})
    val = val.get("permission_mode") if isinstance(val, dict) else None
    return val.strip() if isinstance(val, str) else ""


def push_gates() -> int:
    """``[push].max_gates`` in the machine-wide file: how many pushes may provision and run
    their gate at once (default 2, at least 1). Pushes in other repos wait for a slot.
    """
    return _global_push_number("max_gates", 2, 1)


def push_aging_s() -> float:
    """``[queues.push].aging_s``: seconds for a waiting intent to gain one priority level.

    Default 1800. An item waiting this long moves up at most one level.
    A change takes a daemon reload.
    """
    val = _read(_global_path()).get("queues", {})
    if isinstance(val, dict):
        val = val.get("push", {})
    if isinstance(val, dict):
        val = val.get("aging_s")
    if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
        return float(val)
    return 1800.0


def max_priority_for_role(role: str) -> store.Priority:
    """``[roles.<role>].max_priority``: highest priority an agent in this role may set.

    Defaults to ``Priority.NORMAL`` (0). Set to ``"high"`` in the machine config to
    allow that role to set HIGH. Agents can never set URGENT -- that is for a person only.
    """
    from . import store

    specs = _read(_global_path()).get("roles", {})
    if isinstance(specs, dict):
        spec = specs.get(role)
        if isinstance(spec, dict):
            mp = spec.get("max_priority")
            if isinstance(mp, str):
                try:
                    p = store.parse_priority(mp)
                    return min(p, store.Priority.HIGH)
                except ValueError:
                    pass
    return store.Priority.NORMAL


def push_gate_nice() -> int:
    """``[push].gate_nice`` in the machine-wide file: the niceness of provision and gate
    scripts (default 10, 0 to 19; 0 leaves them as the daemon runs).
    """
    return min(19, _global_push_number("gate_nice", 10, 0))


def push_timeout(cwd: str | None = None, project_name: str | None = None) -> float:
    """``[push].timeout_s``: seconds the push push may take before the daemon
    gives up. Default 300 -- git's plain 120 guillotines a slow network or a
    legitimately large push (issue #14).
    """
    val = get(cwd, "push", "timeout_s", project_name=project_name, default=300.0)
    try:
        return float(val)
    except (TypeError, ValueError):
        return 300.0


def ci_poll(cwd: str | None = None) -> float:
    """``[ci].poll_s``: seconds between GitLab pipeline polls by the daemon.

    Every failed pipeline of a repo with an active session is reported: a DM to
    the agent that pushed the commit, else an urgent post to the project
    channel. Default 60. 0 turns the poller off.
    """
    val = get(cwd, "ci", "poll_s", default=60.0)
    try:
        return max(0.0, float(val))
    except (TypeError, ValueError):
        return 60.0


def push_ci_watch(cwd: str | None = None, project_name: str | None = None) -> float:
    """``[push].ci_watch_s``: seconds the daemon waits for the GitLab pipeline of a pushed commit.

    On a failed pipeline the daemon DMs the pusher the tail of each failed job log. Default
    1800. 0 turns the watch off.
    """
    val = get(cwd, "push", "ci_watch_s", project_name=project_name, default=1800.0)
    try:
        return max(0.0, float(val))
    except (TypeError, ValueError):
        return 1800.0


def push_local_sync(cwd: str | None = None, project_name: str | None = None) -> str:
    """``[push].local_sync`` for this project: how a successful push updates the
    pusher's LOCAL ``main`` (issue #20).

    The daemon pushes to ``origin/main`` but deliberately never touches a working
    checkout's branch mid-edit, so without this local ``main`` drifts further
    behind ``origin/main`` after every push, and agents reach for
    ``git reset --hard`` (which the guard denies).

    - ``"off"`` -- no local git op; today's behavior.
    - ``"ff-only"`` (the default) -- fast-forward local ``main`` to
      ``origin/main`` after the push, and REFUSE (warn, never clobber) when it
      cannot: a diverged local ``main``, or ``main`` checked out in a worktree.
      A refusal never fails the push.
    - ``"reset"`` -- hard-reset local ``main`` to ``origin/main``. Destructive;
      strictly opt-in.

    An unknown value falls back to "ff-only", the safe-by-construction policy.
    """
    mode = str(get(cwd, "push", "local_sync", project_name=project_name, default="ff-only")).lower()
    return mode if mode in ("off", "ff-only", "reset") else "ff-only"


def push_cleanup_lanes(cwd: str | None = None, project_name: str | None = None) -> str:
    """``[push].cleanup_lanes`` for this project (issue #24): what the daemon does
    with a throwaway worktree after a verified-successful push.

    - ``"off"`` (the default) -- leave every worktree in place; today's behavior.
    - ``"merged"`` -- remove the worktree IFF it is a linked worktree with no
      uncommitted tracked changes whose HEAD is already merged into the remote
      target (nothing to lose). Never touches a main checkout or a worktree with
      unpushed work.

    Default off on purpose: cabildo is installed editable, so this runs in the
    live daemon every agent pushes through; a repo opts in once it trusts it.
    An unknown value falls back to ``"off"``.
    """
    mode = str(get(cwd, "push", "cleanup_lanes", project_name=project_name, default="off")).lower()
    return mode if mode in ("off", "merged") else "off"


def destructive_mode(cwd: str | None = None, project_name: str | None = None) -> str:
    """``[destructive].mode`` for this project: "off" or the default "guard".

    "guard" (the default) denies tree-destroying git ops (`reset --hard`, a
    discarding `checkout`/`restore`, `clean -f`, `stash`) whether or not another
    agent shares the tree -- an autonomous agent should not throw away work it
    cannot bring back. "off" turns the guard off for repos that want it. An
    unknown value falls back to "guard", the safe policy.
    """
    mode = str(get(cwd, "destructive", "mode", project_name=project_name, default="guard")).lower()
    return mode if mode in ("guard", "off") else "guard"


def verify_mode(cwd: str | None = None, project_name: str | None = None) -> str:
    """``[verify].mode`` for this project: "off" or the default "guard".

    "guard" (the default) denies ``git commit`` and ``git push`` with ``--no-verify``
    (or ``commit -n``): the hooks and CI are the check, and an agent that skips the hook
    pushes the failure to the next agent. "off" lets a repo allow it. An unknown value
    falls back to "guard", the safe policy.
    """
    mode = str(get(cwd, "verify", "mode", project_name=project_name, default="guard")).lower()
    return mode if mode in ("guard", "off") else "guard"


def spend_mode(cwd: str | None = None, project_name: str | None = None) -> str:
    """``[workspace].spend``: when the mode line shows consumed tokens and cost.

    "auto" (the default) shows it on an API-key login, where there is no subscription
    limit to show instead, and hides it on a subscription. "always" shows it either way,
    which is also how someone on a subscription sees what their work would have cost.
    "never" hides it. An unknown value falls back to "auto".
    """
    mode = str(get(cwd, "workspace", "spend", project_name=project_name, default="auto")).lower()
    return mode if mode in ("auto", "always", "never") else "auto"


def stop_idle_hours(cwd: str | None = None, project_name: str | None = None) -> float:
    """``[workspace].stop_idle_hours``: after how many hours idle the workspace stops a
    Claude it runs (``workspace/idle.py``). Default 24; 0 never stops one. A value that
    is not a number of 0 or more falls back to the default.
    """
    default = 24.0
    value = get(cwd, "workspace", "stop_idle_hours", project_name=project_name, default=default)
    if isinstance(value, bool) or not isinstance(value, int | float) or not value >= 0:
        return default
    return float(value)


@dataclass(frozen=True)
class Lifetime:
    """``[lifetime]``: the timeouts after which the daemon reports a session (LIFE-3).
    Seconds. 0 turns a report off.
    """

    start_timeout: float = 60.0  # ``start_timeout_seconds``: a start with no hook
    stuck_working: float = 1800.0  # ``stuck_working_minutes``: a turn with no hook signal
    stuck_waiting: float = 1800.0  # ``stuck_waiting_minutes``: a prompt with no answer


def lifetime(cwd: str | None = None, project_name: str | None = None) -> Lifetime:
    """``[lifetime]`` for this project. A value that is not a number of 0 or more is the default."""

    def seconds(key: str, unit: float, default: float) -> float:
        value = get(cwd, "lifetime", key, project_name=project_name, default=None)
        ok = isinstance(value, int | float) and not isinstance(value, bool) and value >= 0
        return float(value) * unit if ok else default

    return Lifetime(
        start_timeout=seconds("start_timeout_seconds", 1.0, Lifetime.start_timeout),
        stuck_working=seconds("stuck_working_minutes", 60.0, Lifetime.stuck_working),
        stuck_waiting=seconds("stuck_waiting_minutes", 60.0, Lifetime.stuck_waiting),
    )


def trunk_mode(cwd: str | None = None, project_name: str | None = None) -> str:
    """``[trunk].mode`` for this project: "off" (the default) or "guard".

    "guard" denies an agent committing directly on a protected trunk branch
    (``main``/``master``, or ``[trunk].names``). The daemon advances
    ``origin/main`` from lanes and cannot fast-forward a checkout that carries
    its own commits, so a commit made straight on local ``main`` diverges it
    from origin and drifts one commit further per push to origin until ff can no
    longer reconcile it. Work then belongs on a lane pushed to origin via
    ``request push``; ``main`` stays a ref the daemon keeps current.

    It is "off" by default: a plain commit on ``main`` is the ordinary flow for a
    trunk-based solo repo, and the guard only earns its cost where the daemon is
    actually advancing ``origin/main`` from lanes under concurrent agents — a
    repo opts in with ``[trunk].mode = "guard"`` when it runs that way. An
    unknown value falls back to "off".
    """
    mode = str(get(cwd, "trunk", "mode", project_name=project_name, default="off")).lower()
    return mode if mode in ("guard", "off") else "off"


def trunk_names(cwd: str | None = None, project_name: str | None = None) -> set[str]:
    """``[trunk].names``: the branch names treated as protected trunk by
    ``trunk_mode``. Default ``{"main", "master"}``; a repo whose trunk has
    another name overrides it (e.g. ``names = ["trunk"]``). A non-list value, or
    one that is empty after cleaning, falls back to the default.
    """
    node = get(cwd, "trunk", "names", project_name=project_name, default=None)
    if isinstance(node, (list, tuple)):
        names = {str(n).strip() for n in node if str(n).strip()}
        if names:
            return names
    return {"main", "master"}


@dataclass(frozen=True)
class Role:
    """One ``[roles]`` entry: what the role is for and how many sessions may hold it.

    ``max`` is the most sessions that hold the role at once (0: no limit). ``keep`` is how many
    the repo wants running (0: on demand); it is only reported. ``model`` and ``prompt`` are
    what to start a session of this role with. ``paths`` are the folders of the repo the role
    is about, relative to the repo root (a monorepo's ``apps/api``); only the repo's own
    ``.cabildo/config.toml`` sets them. ``poke`` is how many seconds a holder may be quiet before
    the daemon sends it a digest of what waits (0: never); see ``roles_poke``. ``goal`` is what a
    holder pursues, in at most ``GOAL_MAX`` characters: it is the first thing a new, restarted or
    cleared session of the role reads. ``text`` says what the role is, ``prompt`` is said once when
    a session starts. ``per`` names what
    one session of the role is held for (``"project"``, ``"epoch"``): a session then holds
    ``name:value`` (``researcher:onebit``), and ``max`` counts for each value. ``open`` makes the
    workspace resume the role's last conversation when it starts and nobody holds the role
    (``workspace.open_roles``). ``asks`` is what the role defers to other roles: each ``Ask``
    says the role to ask and the type of question. ``group`` is the folder of the
    ``.cabildo/config.toml`` that writes the role ("" for a role of the machine config), and
    ``inherited`` says that file is above the repo: the role then counts across every session
    below that folder, and only the project of that folder keeps and pokes it.
    ``permission_mode`` is the ``--permission-mode`` of every session that starts with the role
    ("": the person's own default); ``bypassPermissions`` is never kept (ROLES-16).
    """

    name: str
    text: str = ""
    max: int = 0
    keep: int = 0
    model: str = ""
    prompt: str = ""
    paths: tuple[str, ...] = ()
    poke: float = 0.0
    per: str = ""
    restart: tuple[str, ...] = ()
    goal: str = ""
    open: bool = False
    asks: tuple[Ask, ...] = ()
    group: str = ""
    inherited: bool = False
    permission_mode: str = ""

    @property
    def goal_text(self) -> str:
        """The goal to show a session, or "" when there is none or it still has ``{per}``.

        The bare name of a role that sets ``per`` has no value to put in the goal, so it has no
        goal: a session of ``researcher:onebit`` gets one from ``resolve_role``.
        """
        if self.per and "{" + self.per + "}" in self.goal:
            return ""
        return self.goal

    @property
    def has_authority(self) -> bool:
        """Whether this role may act on other sessions: it lists anything in ``restart``."""
        return any(name != "self" for name in self.restart)

    def may_restart(self, target_role: str, *, itself: bool) -> bool:
        """Whether a session of this role may restart ``target_role``.

        ``restart`` lists ``"self"`` (restart its own session), role names (restart a session
        that holds one of them) and ``"*"`` (any other role of the project).
        """
        if itself:
            return "self" in self.restart
        key = store.role_key(target_role)
        return "*" in self.restart or key in self.restart

    def start_dir(self, root: str) -> str:
        """The first of ``paths`` under ``root`` that is a folder, or "" when there is none."""
        for p in self.paths:
            folder = Path(root) / p
            if folder.is_dir():
                return str(folder)
        return ""

    def differs_from(self, running: str | None) -> bool:
        """Whether a session that runs ``running`` is not on the role's preferred ``model``.

        ``model`` is a name or a part of one (``opus`` matches ``claude-opus-5-5``), compared
        without case. A role with no ``model``, or a session whose model is not known, never
        differs.
        """
        want = self.model.strip().lower()
        have = (running or "").strip().lower()
        return bool(want) and bool(have) and want not in have


ASK_MAX = 80  # characters of one ``about`` line
ASK_LINES = 8  # most ``ask`` entries a role may have


@dataclass(frozen=True)
class Ask:
    """One line of ``[roles.<role>.ask]``: the role to ask and the type of question."""

    role: str  # a key of [roles], or "person"
    about: str  # one line, at most ``ASK_MAX`` characters


INSTANCE_VALUE = re.compile(r"[a-z0-9#][a-z0-9._#/-]*")


def split_role(key: str) -> tuple[str, str]:
    """A role key as its name and its value: ``researcher:onebit`` is ``("researcher", "onebit")``.

    A key with no colon has the value ``""``.
    """
    name, _, value = store.role_key(key).partition(":")
    return name, value


def resolve_role(role: str, cwd: str | None, project_name: str | None) -> Role | None:
    """The spec a role key refers to, or None when no ``[roles]`` entry does.

    A bare name gives the entry. ``name:value`` gives the entry of a role that sets ``per``, with
    the name changed to the whole key, ``{per}`` replaced by the value in ``text`` and ``prompt``,
    and ``keep`` 0 (the daemon cannot know which values exist). A colon on a role with no ``per``,
    or a value with spaces or capitals dropped, refers to nothing: it stays a freehand string.
    """
    name, value = split_role(role)
    spec = role_specs(cwd, project_name).get(name)
    if spec is None or not value:
        return spec
    if not spec.per or not INSTANCE_VALUE.fullmatch(value):
        return None
    return replace(
        spec,
        name=f"{name}:{value}",
        text=spec.text.replace("{" + spec.per + "}", value),
        prompt=spec.prompt.replace("{" + spec.per + "}", value),
        goal=spec.goal.replace("{" + spec.per + "}", value),
        keep=0,
    )


#: Claude Code permission modes with no prompt for any tool; no role and no agent sets one.
SKIPS_PERMISSIONS = frozenset({"bypassPermissions", "bypass"})


def _permission_mode(value: Any) -> str:
    """A role's ``permission_mode``: a word, never one that skips every prompt; else ""."""
    if not isinstance(value, str) or value.strip() in SKIPS_PERMISSIONS:
        return ""
    return value.strip() if re.fullmatch(r"[A-Za-z]+", value.strip()) else ""


def role_permission_mode(role: str, cwd: str | None, project_name: str | None) -> str:
    """The ``permission_mode`` of ``role`` in the config, or "" when it has none (ROLES-16)."""
    spec = resolve_role(role, cwd, project_name) if role.strip() else None
    return spec.permission_mode if spec else ""


GOAL_MAX = 600  # characters of a role's ``goal``; a longer one points to a file


def _goal(value: Any) -> str:
    """A role's ``goal``: the text on one line, cut at ``GOAL_MAX``; "" for any other value."""
    if not isinstance(value, str):
        return ""
    flat = " ".join(value.split())
    return flat if len(flat) <= GOAL_MAX else flat[: GOAL_MAX - 1] + "…"


def _names(value: Any) -> tuple[str, ...]:
    """The non-empty strings of a config list, lower case; ``()`` for any other value."""
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(v).strip().lower() for v in value if isinstance(v, str) and v.strip())


_TOOL_NAME = re.compile(r"[a-z][a-z0-9_-]{0,39}")
_PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]*)\}")
TOOL_TYPES = ("string", "integer", "number", "boolean")


@dataclass(frozen=True)
class ToolParam:
    """One argument of a role's tool."""

    name: str
    type: str = "string"  # one of ``TOOL_TYPES``
    text: str = ""
    required: bool = True
    max_chars: int = 20_000  # of a string argument


@dataclass(frozen=True)
class ModelBackend:
    """A tool answered by one stateless call on ``model``; ``prompt`` has ``{param}`` slots."""

    model: str
    prompt: str
    max_output_chars: int = 8_000


@dataclass(frozen=True)
class CommandBackend:
    """A tool answered by a program: a fixed argv, the arguments as JSON on its stdin."""

    command: tuple[str, ...]


@dataclass(frozen=True)
class RoleTool:
    """A tool that a role offers to other roles, from ``[roles.<role>.tools.<name>]``.

    ``callers`` are the roles that may call it (empty: any role of the project). ``confirm`` asks
    a person before a call. ``per_day`` and ``usd_per_day`` cap the calls of one day, and
    ``usd_per_day`` counts for a model backend only.
    """

    role: str
    name: str
    text: str
    params: tuple[ToolParam, ...]
    backend: ModelBackend | CommandBackend
    callers: tuple[str, ...] = ()
    confirm: bool = False
    timeout: float = 120.0
    per_day: int = 50
    usd_per_day: float = 1.0

    @property
    def key(self) -> str:
        """``role.tool``: how a call names it."""
        return f"{self.role}.{self.name}"


def _number(value: Any, low: float, high: float, default: float) -> float:
    ok = isinstance(value, (int, float)) and not isinstance(value, bool)
    return min(high, max(low, float(value))) if ok else default


def _tool(role: str, name: str, raw: Any) -> RoleTool | None:
    if not isinstance(raw, dict) or not _TOOL_NAME.fullmatch(name):
        return None
    model, prompt, command = raw.get("model"), raw.get("prompt"), raw.get("command")
    backend: ModelBackend | CommandBackend
    if isinstance(model, str) and model.strip() and isinstance(prompt, str) and prompt.strip():
        if command is not None:
            return None  # two backends: no guess about which one is meant
        backend = ModelBackend(
            model.strip(),
            prompt,
            int(_number(raw.get("max_output_chars"), 100, 100_000, 8_000)),
        )
    elif isinstance(command, list) and command and all(isinstance(c, str) and c for c in command):
        backend = CommandBackend(tuple(command))
    else:
        return None
    raw_params = raw.get("params")
    declared: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
    params = [_param(str(k), v) for k, v in declared.items()]
    if not declared and isinstance(backend, ModelBackend):
        params = [ToolParam(n) for n in dict.fromkeys(_PLACEHOLDER.findall(backend.prompt))]
    callers = raw.get("callers")
    return RoleTool(
        role=role,
        name=name,
        text=raw["text"].strip() if isinstance(raw.get("text"), str) else "",
        params=tuple(p for p in params if p is not None),
        backend=backend,
        callers=tuple(store.role_key(c) for c in callers if isinstance(c, str) and c.strip())
        if isinstance(callers, list)
        else (),
        confirm=raw.get("confirm") is True,
        timeout=_number(raw.get("timeout"), 5, 600, 120.0),
        per_day=int(_number(raw.get("per_day"), 1, 1000, 50)),
        usd_per_day=_number(raw.get("usd_per_day"), 0.01, 100.0, 1.0),
    )


def _param(name: str, raw: Any) -> ToolParam | None:
    if not isinstance(raw, dict) or not _TOOL_NAME.fullmatch(name):
        return None
    kind = raw.get("type", "string")
    return ToolParam(
        name=name,
        type=kind if kind in TOOL_TYPES else "string",
        text=raw["text"].strip() if isinstance(raw.get("text"), str) else "",
        required=raw.get("required") is not False,
        max_chars=int(_number(raw.get("max_chars"), 1, 200_000, 20_000)),
    )


def role_tools(project_name: str | None = None) -> dict[str, RoleTool]:
    """The tools roles offer, by ``role.tool``, from the machine-wide file only.

    ``[roles.<role>.tools.<name>]`` applies to every project and
    ``[project.<name>.roles.<role>.tools.<name>]`` to one project, which wins. A repo's own config
    cannot define a tool: a cloned repo must not run a program or spend money. An entry that is
    not valid, or has no backend or two, is ignored.
    """
    glob = _read(_global_path())
    sources: list[Any] = [glob.get("roles")]
    projects = glob.get("project")
    if project_name and isinstance(projects, dict):
        table = projects.get(project_name.lower())
        sources.append(table.get("roles") if isinstance(table, dict) else None)
    out: dict[str, RoleTool] = {}
    for roles_table in sources:
        for role, entry in roles_table.items() if isinstance(roles_table, dict) else ():
            found = entry.get("tools") if isinstance(entry, dict) else None
            for name, raw in found.items() if isinstance(found, dict) else ():
                tool = _tool(store.role_key(str(role)), str(name).strip().lower(), raw)
                if tool is not None:
                    out[tool.key] = tool
    return out


# Options a feed reads itself, not ``options``.
_FEED_KEYS = frozenset({"role", "kind", "urgent", "every", "dedupe", "per_day"})
MIN_FEED_EVERY = 900.0  # seconds: a digest wakes an idle session, so not more often than this


@dataclass(frozen=True)
class Feed:
    """One source of outside events for a role, from ``[project.<name>.feeds.<feed>]``.

    ``kind`` names where events come from and is open: ``post`` (``cabildo feed post``) and
    ``command`` (a program whose output lines are events; ``options`` has its ``command``) are
    served today, and any other name is kept for a connector that reads its own ``options``
    (``host`` and ``user`` of an ``imap`` feed, ``channel`` of a ``slack`` feed). ``urgent`` is a
    regular expression: an event that matches skips ``every``. ``dedupe`` is how
    long the same text counts as one event with a count. ``per_day`` caps the digests that wake
    an idle session each day.
    """

    name: str
    project: str
    role: str
    kind: str = "post"
    urgent: str = ""
    every: float = 3600.0
    dedupe: float = 3600.0
    per_day: int = 12
    options: tuple[tuple[str, str], ...] = ()  # the other keys of the table, as text

    def option(self, key: str, default: str = "") -> str:
        """The value of a kind-specific option, or ``default``."""
        return dict(self.options).get(key, default)


def feeds() -> dict[tuple[str, str], Feed]:
    """Every feed of the machine-wide file, by project and feed name (both lowercase).

    Only ``~/.cabildo/config.toml`` is read: a repo's own config cannot define a feed, because a
    cloned repo could point a command or a log feed at a private file. A feed with no ``role``,
    or a ``kind`` that is not text, is ignored. An ``urgent`` that is not a valid
    regular expression is dropped.
    """
    root = _read(_global_path()).get("project")
    out: dict[tuple[str, str], Feed] = {}
    for project, table in root.items() if isinstance(root, dict) else ():
        found = table.get("feeds") if isinstance(table, dict) else None
        for name, raw in found.items() if isinstance(found, dict) else ():
            feed = _feed(str(project).strip().lower(), str(name).strip().lower(), raw)
            if feed is not None:
                out[(feed.project, feed.name)] = feed
    return out


def _feed(project: str, name: str, raw: Any) -> Feed | None:
    if not isinstance(raw, dict) or not name:
        return None
    role = raw.get("role")
    kind = raw.get("kind", "post")
    if (
        not isinstance(role, str)
        or not role.strip()
        or not isinstance(kind, str)
        or not kind.strip()
    ):
        return None
    urgent = raw.get("urgent")
    try:
        if isinstance(urgent, str) and urgent:
            re.compile(urgent)
    except re.error:
        urgent = ""
    day = raw.get("per_day")
    return Feed(
        name=name,
        project=project,
        role=store.role_key(role),
        kind=kind.strip().lower(),
        urgent=urgent if isinstance(urgent, str) else "",
        every=max(MIN_FEED_EVERY, _duration(raw.get("every")) or 3600.0),
        dedupe=_duration(raw.get("dedupe")) or 3600.0,
        per_day=min(100, day)
        if isinstance(day, int) and not isinstance(day, bool) and day > 0
        else 12,
        options=tuple(
            (str(k), str(v))
            for k, v in raw.items()
            if k not in _FEED_KEYS and isinstance(v, (str, int, float)) and not isinstance(v, bool)
        ),
    )


def _count(value: Any) -> int:
    """A non-negative whole number from a config value, else 0 (a bool is not a number)."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


_UNITS = {"m": 60.0, "h": 3600.0, "d": 86400.0}


def _duration(value: Any) -> float:
    """Seconds from ``"30m"``, ``"6h"`` or ``"1d"``; 0.0 for anything else."""
    if not isinstance(value, str) or len(value.strip()) < 2:
        return 0.0
    text = value.strip().lower()
    unit = _UNITS.get(text[-1])
    try:
        number = float(text[:-1])
    except ValueError:
        return 0.0
    return number * unit if unit and number > 0 else 0.0


def _paths(value: Any) -> tuple[str, ...]:
    """Folders of a repo from a config value: a string or a list of strings.

    A folder is relative to the repo root: ``./`` and a trailing ``/`` are removed, and an
    absolute path, a path with ``..`` and anything that is not a string are dropped.
    """
    items = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        folder = item.strip().removeprefix("./").rstrip("/")
        if not folder or folder.startswith("/") or ".." in folder.split("/"):
            continue
        if folder not in out:
            out.append(folder)
    return tuple(out)


def _repo_roles(cwd: str | None) -> dict[str, Any]:
    """The ``[roles]`` table of the repo's own config file, or ``{}``."""
    node = _read(Path(tree_root(cwd)) / ".cabildo" / "config.toml").get("roles")
    return node if isinstance(node, dict) else {}


def _repo_role_paths(cwd: str | None) -> dict[str, tuple[str, ...]]:
    """The ``path`` of each role in the repo's own config file, by lowercase role name.

    The merged settings are not used: a ``path`` in ``~/.cabildo/config.toml`` would apply to
    every repo that has a role of that name.
    """
    node = _repo_roles(cwd)
    return {
        str(name).strip().lower(): _paths(value.get("path"))
        for name, value in node.items()
        if isinstance(value, dict)
    }


_asks_log = _logging.getLogger(__name__)


def _asks(raw: Any) -> tuple[Ask, ...]:
    """Parse ``[roles.<name>.ask]``: a dict of role-key to one-line ``about``.

    Wrong types are ignored. ``about`` is stripped of newlines and cut at ``ASK_MAX``. At most
    ``ASK_LINES`` entries are kept; extras are dropped with a log warning. ``person`` is kept as-is.
    """
    if not isinstance(raw, dict):
        return ()
    out: list[Ask] = []
    for key, val in raw.items():
        if not isinstance(key, str) or not isinstance(val, str):
            continue
        rk = store.role_key(key) if key.strip().lower() != "person" else "person"
        if not rk:
            continue
        about = " ".join(val.split())[:ASK_MAX]
        if not about:
            continue
        out.append(Ask(rk, about))
    if len(out) > ASK_LINES:
        _asks_log.warning(
            "role ask: more than %d entries, dropping %d", ASK_LINES, len(out) - ASK_LINES
        )
        out = out[:ASK_LINES]
    return tuple(out)


def role_specs(cwd: str | None = None, project_name: str | None = None) -> dict[str, Role]:
    """``[roles]`` for this project as a mapping of role name to ``Role``.

    An entry is a string (the text; no limit) or a table with ``text``, ``max``, ``keep``,
    ``model``, ``permission_mode``, ``prompt``, ``goal``, ``path``, ``poke`` (``"6h"``), ``per``, ``restart``,
    ``open`` and ``ask``. Names are lowercase. An entry of another type, or a field of the wrong
    type, is ignored. A ``keep`` above ``max`` is lowered to ``max``. A role that only a config file
    above the repo writes is ``inherited`` (see ``parent_config``).
    """
    node = get(cwd, "roles", project_name=project_name, default={})
    if not isinstance(node, dict):
        return {}
    where = _repo_role_paths(cwd)
    out: dict[str, Role] = {}
    for raw, value in node.items():
        name = str(raw).strip().lower()
        if not name:
            continue
        if isinstance(value, str):
            out[name] = Role(name, value)
        elif isinstance(value, dict):
            limit = _count(value.get("max"))
            keep = _count(value.get("keep"))
            out[name] = Role(
                name,
                text=value["text"] if isinstance(value.get("text"), str) else "",
                max=limit,
                keep=min(keep, limit) if limit else keep,
                model=value["model"] if isinstance(value.get("model"), str) else "",
                prompt=value["prompt"] if isinstance(value.get("prompt"), str) else "",
                paths=where.get(name, ()),
                poke=_duration(value.get("poke")),
                per=value["per"].strip().lower() if isinstance(value.get("per"), str) else "",
                restart=_names(value.get("restart")),
                goal=_goal(value.get("goal")),
                open=value.get("open") is True,
                asks=_asks(value.get("ask")),
                permission_mode=_permission_mode(value.get("permission_mode")),
            )
    return _with_groups(out, cwd)


def _with_groups(specs: dict[str, Role], cwd: str | None) -> dict[str, Role]:
    """Say which config file writes each role: the repo's own, or the one above it."""
    own = {str(n).strip().lower() for n in _repo_roles(cwd)}
    folder, above = parent_config(cwd)
    parent = {str(n).strip().lower() for n in above}
    root = tree_root(cwd)
    out: dict[str, Role] = {}
    for name, spec in specs.items():
        if name in own:
            out[name] = replace(spec, group=root)
        elif name in parent:
            out[name] = replace(spec, group=folder, inherited=True)
        else:
            out[name] = spec
    return out


def roles(cwd: str | None = None, project_name: str | None = None) -> dict[str, str]:
    """``[roles]`` for this project: a mapping of role name to responsibilities text.

    Agents may ``set_role`` to a name in here (and inherit its text) or to a freehand string
    not listed here. Empty by default. See ``role_specs`` for the limits of each role.
    """
    return {name: spec.text for name, spec in role_specs(cwd, project_name).items()}


def roles_autostart(cwd: str | None = None, project_name: str | None = None) -> bool:
    """``[roles].autostart``: whether the daemon starts a session for each role short of its
    ``keep``. Off by default: a session costs tokens, so a project opts in.
    """
    return get(cwd, "roles", "autostart", project_name=project_name, default=False) is True


def roles_wait_for_workspace() -> bool:
    """Whether the daemon waits for an open workspace before it starts kept roles and watches them.

    On by default: a person who has not opened cabildo gets no sessions, no token use and no
    alerts. ``[roles] autostart_without_workspace = true`` in the machine config turns the wait
    off, for a machine that must keep a role such as ``on-call`` running with nobody at it.
    """
    return get(None, "roles", "autostart_without_workspace", default=False) is not True


def wake_max_per_hour() -> int:
    """``[wake] max_per_hour``: how many times the daemon may resume a session per hour.

    Default 6. Set to 0 to disable the wake action entirely.
    """
    val = get(None, "wake", "max_per_hour", default=6)
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return 6


def approvals_guard(cwd: str | None = None, project_name: str | None = None) -> str:
    """``[approvals].guard``: what the PreToolUse hook does with a tool call that only a person may
    allow (``guard_kinds``). ``"ask"`` (default) shows the permission prompt, ``"log"`` only
    records a metrics event, ``"off"`` does nothing. Any other value is ``"ask"``.
    """
    mode = get(cwd, "approvals", "guard", project_name=project_name, default="ask")
    return mode if mode in ("ask", "log", "off") else "ask"


def grants_approver(cwd: str | None = None, project_name: str | None = None) -> str:
    """``[grants].approver`` for this project: who decides a cross-project access
    request aimed at it (issue #26).

    - ``"human"`` (the default) -- the request is put to the human; nothing
      connects without them.
    - ``"project"`` -- any active agent in this project may decide, enabling
      autonomous cross-project coordination.

    An unknown value falls back to ``"human"``, the conservative policy.
    """
    val = str(get(cwd, "grants", "approver", project_name=project_name, default="human")).lower()
    return val if val in ("human", "project") else "human"


def record_messages(cwd: str | None = None, project_name: str | None = None) -> bool:
    """``[record].messages`` for this project: default False.

    True opts this repo's conversation turns into cabildo's own DB (the daemon,
    started with --save-messages, ingests its transcripts). Off by default and
    per-project on purpose: a repo whose transcripts must never enter the shared
    bus never sets it, and nothing is recorded for it.
    """
    val = get(cwd, "record", "messages", project_name=project_name, default=False)
    return val is True or str(val).strip().lower() in ("1", "true", "yes", "on")


def context_warning(cwd: str | None = None, project_name: str | None = None) -> tuple[int, float]:
    """``[context]``: ``warn_tokens`` and ``interval_s`` of the large-context warning.

    A session whose last turn read at least ``warn_tokens`` (default 250000) is told so on its next
    prompt, at most once per ``interval_s`` (default 1800). ``warn_tokens = 0`` turns it off.
    """

    def number(key: str, default: float) -> float:
        val = get(cwd, "context", key, project_name=project_name, default=default)
        ok = isinstance(val, (int, float)) and not isinstance(val, bool)
        return float(val) if ok else default

    return int(number("warn_tokens", 250_000)), number("interval_s", 1800.0)


def timeline_interval(cwd: str | None = None, project_name: str | None = None) -> float:
    """``[timeline].interval_s``: minimum seconds between wall-clock timeline
    lines injected into a session (see notify.timeline_text). Default 600 (ten
    minutes). ``0`` or a negative value turns the timeline off.

    Hooks have no timer, so this is a floor, not a schedule: the line rides the
    next hook event (a tool call mid-turn, the prompt on an idle session), and an
    interval passing while a session sits idle just means the next event carries a
    slightly older-than-``interval`` gap.
    """
    val = get(cwd, "timeline", "interval_s", project_name=project_name, default=600.0)
    try:
        return float(val)
    except (TypeError, ValueError):
        return 600.0


def timeline_heartbeat(cwd: str | None = None, project_name: str | None = None) -> float:
    """``[timeline].heartbeat_s``: if > 0, the Stop hook fires a one-shot heartbeat
    nudge (see notify.heartbeat_reason) when this many seconds have passed since the
    session's last one, forcing one more turn before it idles. Default 0 (off).

    Bounded by design: the Stop hook honours ``stop_hook_active``, so the nudge can
    only ever buy a single extra turn, never a runaway loop. It cannot wake a
    session that has already stopped — no hook can — only defer an imminent idle.
    """
    val = get(cwd, "timeline", "heartbeat_s", project_name=project_name, default=0.0)
    try:
        return float(val)
    except (TypeError, ValueError):
        return 0.0


def link_friends(cwd: str | None = None, project_name: str | None = None) -> set[str]:
    """``[link].friends`` for this project: the other projects it names as friends,
    lowercased. Links are MUTUAL — this list is only half of a link; the other
    project must name this one back (or be ``[link].open``) before the two can see
    or message each other on the bus (see cloud.peers_visible). Empty by default,
    so a project stays isolated until it opts in. A non-list value reads as empty.
    """
    node = get(cwd, "link", "friends", project_name=project_name, default=None)
    if isinstance(node, (list, tuple)):
        return {str(n).strip().lower() for n in node if str(n).strip()}
    return set()


def link_open(cwd: str | None = None, project_name: str | None = None) -> bool:
    """``[link].open`` for this project: default False.

    True means "friends = everyone" — the project accepts every other project on
    the bus without naming them, for a shared/open project others may freely reach.
    It still composes with the mutual rule: an open project satisfies its own half
    of every link automatically, so anyone who names it (or is itself open) links.
    """
    val = get(cwd, "link", "open", project_name=project_name, default=False)
    return val is True or str(val).strip().lower() in ("1", "true", "yes", "on")


def watch_topic(cwd: str | None = None, project_name: str | None = None) -> str | None:
    """``[watch].topic`` for this project, resolving the ``"project"`` sentinel
    to this repo's own channel. ``None`` means "unset" -- the caller keeps its
    own default (all channels).
    """
    topic = get(cwd, "watch", "topic", project_name=project_name, default=None)
    if topic is None:
        return None
    topic = str(topic)
    if topic == WATCH_TOPIC_PROJECT:
        name = project_name
        if name is None:
            try:
                _, name = git_project(cwd)
            except Exception:
                return None
        return store.project_topic(name) if name else None
    return topic


# --------------------------------------------------------------------------- #
# [project.<name>.remote] -- cross-machine sync over a tunnel (wan.py)
# --------------------------------------------------------------------------- #
def remote_tables() -> dict[str, dict[str, Any]]:
    """``[project.<name>.remote]`` of the machine-wide config, by project name.

    The daemon reads only this file: it cannot discover repos, and a token does not
    belong in a repo's committed config.
    """
    projects = _read(_global_path()).get("project")
    if not isinstance(projects, dict):
        return {}
    return {
        name: section["remote"]
        for name, section in projects.items()
        if isinstance(section, dict) and isinstance(section.get("remote"), dict)
    }


# --------------------------------------------------------------------------- #
# [names] -- where the file with your session names is kept
# --------------------------------------------------------------------------- #
def names_file() -> Path | None:
    """``[names] file`` of the machine-wide config, with ``~`` expanded; None when unset."""
    table = _read(_global_path()).get("names")
    value = table.get("file") if isinstance(table, dict) else None
    return Path(value).expanduser() if isinstance(value, str) and value else None


# --------------------------------------------------------------------------- #
# [gateway] -- the local gateway Claude Code sends its model requests to
# --------------------------------------------------------------------------- #
def gateway_table() -> dict[str, Any]:
    """``[gateway]`` of the machine-wide config, as a dict.

    A repo's config is never read: it could point your model traffic, and the credentials in it,
    at a host it controls.
    """
    table = _read(_global_path()).get("gateway")
    return dict(table) if isinstance(table, dict) else {}


# --------------------------------------------------------------------------- #
# [jupyter] and [jupyter.runners.<name>] -- runners that run code as you
# --------------------------------------------------------------------------- #
def jupyter_table() -> dict[str, Any]:
    """``[jupyter]`` of the machine-wide config, as a dict.

    A repo's config is never read: a runner runs code as you, and a committed file could
    otherwise pick its packages, environment and startup code.
    """
    table = _read(_global_path()).get("jupyter")
    return dict(table) if isinstance(table, dict) else {}


def health_table() -> dict[str, Any]:
    """``[health]`` of the machine-wide config, as a dict (see ``health.py``).

    Only the global file is read: a repo's config must not start recording the person.
    """
    table = _read(_global_path()).get("health")
    return dict(table) if isinstance(table, dict) else {}


def browser_number(name: str, default: float) -> float:
    """``[browser] <name>`` of the machine-wide config as a number, or ``default``.

    Only the global file is read. A value that is not a number, or is negative, is ignored.
    """
    browser = _read(_global_path()).get("browser")
    value = browser.get(name) if isinstance(browser, dict) else None
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        return default
    return float(value)


def browser_passkey_vault() -> str:
    """``[browser.passkey] vault`` of the machine-wide config, or "" when unset.

    Only the global file is read: a repo's committed config must not choose where keys are kept.
    """
    browser = _read(_global_path()).get("browser")
    table = browser.get("passkey") if isinstance(browser, dict) else None
    vault = table.get("vault") if isinstance(table, dict) else None
    return vault if isinstance(vault, str) else ""


# --------------------------------------------------------------------------- #
# [browser.login.<site>] -- 1Password references for browser_login
# --------------------------------------------------------------------------- #
def browser_login_tables() -> dict[str, Any]:
    """``[browser.login.<site>]`` of the machine-wide config, by site name.

    Only the global file is read. A repo's committed config could otherwise point a site at an
    origin it controls.
    """
    browser = _read(_global_path()).get("browser")
    login = browser.get("login") if isinstance(browser, dict) else None
    return dict(login) if isinstance(login, dict) else {}


def authority_refusal(role: str, cwd: str | None, project_name: str | None) -> str | None:
    """Why an agent may not take ``role`` for itself or a sibling, or None when it may.

    A role that may act on other sessions (``restart`` lists a role or ``*``) is given by the
    keep supervisor, by ``restart``, or by a person with a tag. An agent that calls ``set_role``,
    ``sibling_start`` or ``sessions_tag`` for such a role would otherwise inherit its power.
    """
    spec = resolve_role(role, cwd, project_name)
    if spec is None or not spec.has_authority:
        return None
    return (
        f"role '{spec.name}' may act on other sessions, so an agent cannot take it. "
        "The keep supervisor, restart, or a person tagging the session gives it."
    )
