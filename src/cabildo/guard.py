"""Decision logic for the PreToolUse guard hook: stop the git collisions that
concurrent agents cause, before they happen rather than after.

Six conventions are enforced, all scoped to the session's own project:

  * ``git push`` — denied while ``push:<project_name>`` is held by someone else,
    and *also* denied while any other agent in the same checkout has ``wrote_at``
    set, with the reason pointing at ``request push``. Claim ``push:<project>``
    yourself to push by hand. (A push the remote then rejects non-fast-forward is
    not a collision to pre-block — ``push_failure_recipe`` coaches the recovery.)
  * force/delete push — ``git push --force``/``-f``/``--force-with-lease``/
    ``--delete``/``+<refspec>`` — denied by default whether or not a peer is live,
    because it rewrites or drops a remote ref and destroys committed work that
    lives only on the remote, which no fetch+rebase can recover. A repo opts out
    with ``[destructive].mode = "off"`` — a force-push is the remote-side member
    of the destructive family.
  * ``--no-verify`` — ``git commit``/``push`` that skips the repo's git hooks is denied
    whether or not a peer is live. A repo opts out with ``[verify].mode = "off"``.
  * destructive git — ``git reset --hard``, a discarding ``checkout``/
    ``restore``, ``clean -f``, a tree-wide ``stash`` — is denied by default
    whether or not another agent is active, because it wipes uncommitted work an
    autonomous agent cannot bring back, dangerous even to a lone tree. A repo
    opts out with ``[destructive].mode = "off"``.
  * mutating git in a shared checkout — any op that writes the index, working
    tree, or HEAD (``add``, ``commit``, ``checkout``/``switch``, ``reset``,
    ``restore``, ``merge``, ``rebase``, …) — is denied while another agent stands
    in the *same* working tree, because that one checkout has one index, one
    tree, and one HEAD for them to collide on. The fix is not to referee each
    collision but to stop sharing the checkout: a worktree has its own, so the
    deny points at ``git worktree add``.
  * committing on a protected trunk — ``git commit`` while ``main``/``master``
    (or ``[trunk].names``) is checked out — is denied only where a repo opts in
    with ``[trunk].mode = "guard"``, because the daemon can only fast-forward a
    local trunk and a commit made straight on it diverges it from origin,
    drifting further behind every push to origin until ff can no longer reconcile
    it. It is off by default: a plain commit on ``main`` is the ordinary
    trunk-based flow, and the guard earns its cost only under the daemon-advances-
    origin/main-from-lanes model. Where on, branch and push from there instead.

Deny only ever fires against a live peer, a claim held by *someone else*, or a
discard that is irrecoverable on its own; everything else falls through to the
client's normal permission flow. Each reason names the holder/peers and the way
through, so the denied agent can go negotiate on the bus or move to a worktree
instead of retrying blind.
"""

from __future__ import annotations

import os
import re
import shlex
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from . import config, store
from .context import git_project, resolve_claude_pid, tree_root


@dataclass(frozen=True)
class Actor:
    """Who is acting, for the guard's decisions — a real cabildo session, or a
    bare human at a terminal (``session_id == HUMAN``). Threaded through every
    ``_deny_*`` so the same checks serve the PreToolUse hook (a session row) and
    the git-hook CLI (a synthesised actor) alike.
    """

    session_id: str
    cwd: str | None
    project: str | None
    project_name: str | None
    handle: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Actor:
        return cls(
            session_id=row["session_id"],
            cwd=row["cwd"],
            project=row["project"],
            project_name=row["project_name"],
            handle=row["handle"],
        )


# Pathspecs that name "the whole tree" rather than a specific file, so a discard
# that carries one is not path-scoped.
_WHOLE_TREE_PATHSPECS = {".", ":/", "*"}
# stash subcommands that inspect or re-apply, never discarding the working tree.
_STASH_SAFE = {"list", "show", "pop", "apply", "branch"}
# git's own options that swallow the next token, so the subcommand is found past
# `git -C /repo add`.
_GIT_OPT_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}

# git subcommands that write the index, the working tree, or HEAD — the single
# copy of each that a shared checkout has. Read-only inspection (status/log/diff/
# show/branch-list/stash-list) is deliberately absent and never denied.
_CHECKOUT_MUTATORS = {
    "add", "commit", "checkout", "switch", "restore", "reset", "clean", "stash",
    "merge", "rebase", "pull", "cherry-pick", "revert", "am", "apply", "mv", "rm", "branch",
}  # fmt: skip


def _argvs(command: str) -> list[list[str]]:
    """A shell string split into one argv per command.

    Tokenising is what keeps `git commit -m "add -A support"` out of the
    subcommand checks: the message is a single token, and a token is not a flag.
    `punctuation_chars` makes the shell operators their own tokens even when
    glued to a word (`git add x; git reset` splits into two commands, not one
    argv with a `x;` token that hides the reset — #35 review). Unparseable input
    yields nothing — this guard catches the ordinary case, it does not try to
    out-parse bash.
    """
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>()")
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:  # unbalanced quotes; not ours to fix
        return []
    out: list[list[str]] = []
    cur: list[str] = []
    for tok in tokens:
        # punctuation_chars groups a run of operator chars into one token, so a
        # separator token is any token made only of them (';', '&&', '||', '|').
        if tok and all(ch in ";&|<>()" for ch in tok):
            if cur:
                out.append(cur)
            cur = []
        else:
            cur.append(tok)
    if cur:
        out.append(cur)
    return out


def _git_subcommand(argv: list[str]) -> tuple[str | None, list[str]]:
    """(subcommand, its arguments) for a git argv, skipping git's own options."""
    if not argv or os.path.basename(argv[0]) != "git":
        return None, []
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok in _GIT_OPT_WITH_VALUE:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return tok, argv[i + 1 :]
    return None, []


def _is_push(command: str) -> bool:
    """True if `command` runs `git push` — the subcommand, not the word.

    Tokenised for the same reason as the rest, plus one this file learned the
    hard way: `git stash push -m wip` contains "push" and is its opposite. A
    pattern that reads the string mislabels it; reading the subcommand cannot.
    """
    return any(_git_subcommand(argv)[0] == "push" for argv in _argvs(command))


def _push_target(command: str) -> str | None:
    """Best-effort: the remote branch a ``git push`` targets, for the recovery
    recipe. ``git push origin main`` -> main; ``git push origin HEAD:release`` ->
    release; a bare ``git push`` or anything unparsed -> None (the recipe then
    uses a ``<branch>`` placeholder the agent fills in).
    """
    for argv in _argvs(command):
        sub, rest = _git_subcommand(argv)
        if sub != "push":
            continue
        positionals = [a for a in rest if not a.startswith("-")]
        if len(positionals) >= 2:
            dst = positionals[1].split(":")[-1].lstrip("+")
            if dst and dst != "HEAD":
                return dst
    return None


# The remote rejected a push because our tip is behind — the only push failure
# the fetch+rebase recipe answers. Other failures (auth, no such remote) are not
# ours to coach. Matched case-insensitively against the command's output.
_PUSH_REJECTED = re.compile(
    r"non-fast-forward|fetch first|\[rejected\]|stale info|tip of your current branch is behind",
    re.IGNORECASE,
)


def push_failure_recipe(command: str, output: str | None) -> str | None:
    """The non-destructive recovery for a ``git push`` the remote rejected because
    it moved (non-fast-forward), or None if this was not a rejected push.

    This is the whole point of *not* pre-blocking an ordinary push: git already
    rejects the loser of a race, and the correct recovery is fetch + rebase +
    re-push. The danger was never the rejection — it is an agent reaching for
    ``reset --hard``/``push --force``/a merge ``pull`` for lack of the right
    instruction, and those discard the commits it has not fetched yet. So hand it
    the instruction at the moment it is rejected. Pure text match on the output,
    identical for Claude Code's ``tool_response`` and Codex's.
    """
    if not command or not output or not _is_push(command) or not _PUSH_REJECTED.search(output):
        return None
    branch = _push_target(command) or "<branch>"
    return (
        "cabildo: that push was rejected — the remote moved since you last fetched "
        "(someone pushed in between). Recover without discarding their commits:\n"
        "    git fetch origin\n"
        f"    git rebase origin/{branch}\n"
        f"    git push origin HEAD:{branch}\n"
        "If the rebase conflicts, resolve and `git rebase --continue`, or `git rebase "
        "--abort` to back out and coordinate on the bus. Do NOT `git reset --hard`, "
        "`git push --force`, or a merge `git pull` here — each discards the commits "
        "you have not fetched yet."
    )


def _paths_after_ddash(args: list[str]) -> list[str]:
    """Everything after a lone ``--`` end-of-options marker; [] if there is none."""
    return args[args.index("--") + 1 :] if "--" in args else []


@dataclass(frozen=True)
class Discard:
    """A git command the destructive guard denies: its name, and what it reaches."""

    label: str
    reach: str
    instead: str = "Commit or stash-list what matters first."


_WHOLE_TREE = "clears uncommitted work across the whole tree"


def _destroys_tree(argv: list[str]) -> Discard | None:
    """The discard of a git command that throws away working-tree state, else None.

    Classified on *tokens* (via _git_subcommand), not the raw string, for two
    things the raw-regex form got wrong (issue #19):

      * a destructive word inside a quoted argument (``grep "git stash"``) is
        never a git argv, so it never matches — no false positive on a mention.
      * a discard limited to named paths (``git restore <path>``,
        ``git stash push -- <paths>``) is told apart from its tree-wide form; it
        cannot reach a peer's other files, so it is allowed.

    Deny is the safe default: an ambiguous or whole-tree discard is denied, and
    only a discard clearly scoped to named paths is let through.
    """
    sub, args = _git_subcommand(argv)
    if sub is None:
        return None
    if sub == "reset":
        if "--hard" not in args:
            return None
        return Discard("git reset --hard", _WHOLE_TREE)
    if sub == "checkout":
        # A discard: `checkout .` or a path-restricted `checkout ... -- <path>`.
        # A plain branch switch is the shared-checkout rule's job, not this one.
        paths = _paths_after_ddash(args)
        swept = any(a in _WHOLE_TREE_PATHSPECS for a in args if not a.startswith("-"))
        if "--" not in args and not swept:
            return None
        if swept or not paths or any(_sweeps_tree(p) for p in paths):
            return Discard("git checkout (discard)", _WHOLE_TREE)
        return Discard(
            "git checkout (discard)",
            f"overwrites uncommitted work in {', '.join(paths)}",
            "To restore named files, use `git restore --source=HEAD --staged --worktree -- "
            "<path>` (denied while another agent has written in this checkout).",
        )
    if sub == "restore":
        # --staged only unstages; it leaves the working tree untouched.
        if "--staged" in args and "--worktree" not in args:
            return None
        specs = _paths_after_ddash(args) or [a for a in args if not a.startswith("-")]
        concrete = [s for s in specs if s not in _WHOLE_TREE_PATHSPECS]
        return None if concrete else Discard("git restore (discard)", _WHOLE_TREE)
    if sub == "clean":
        forceful = any(
            a == "--force" or (a.startswith("-") and not a.startswith("--") and "f" in a[1:])
            for a in args
        )
        if not forceful:
            return None
        if "--dry-run" in args or _has_short_flag(args, "n", value_taking="e"):
            return Discard(
                "git clean -f",
                "is a forced clean, which this guard denies even as a dry run",
                "To list the files, run `git clean -n` without `-f`.",
            )
        return Discard("git clean -f", "deletes untracked files, which git cannot bring back")
    if sub == "stash":
        action = next((a for a in args if not a.startswith("-")), None)
        if action in _STASH_SAFE:
            return None
        if action == "push" and any(
            s not in _WHOLE_TREE_PATHSPECS for s in _paths_after_ddash(args)
        ):
            return None  # `git stash push -- <paths>`: path-scoped, safe
        if args and args[0] in ("create", "store"):
            return Discard("git stash", "writes a stash entry, which this guard does not allow", "")
        if args and args[0] in ("drop", "clear"):
            action = args[0]
            which = "one stash entry" if action == "drop" else "every stash entry"
            return Discard(
                f"git stash {action}",
                f"deletes {which} (the working tree is not touched), and cabildo cannot tell "
                "your entry from another agent's",
                "Leave the entry in the stash list.",
            )
        return Discard("git stash", "moves uncommitted work of the whole tree into the stash")
    return None


def _force_pushes(argv: list[str]) -> str | None:
    """Label for a ``git push`` that rewrites or deletes a remote ref, else None.

    This is the one git op that destroys another agent's already-*committed*
    work: a plain push is rejected non-fast-forward and recovered with
    fetch+rebase, but ``--force`` overwrites the remote tip and ``--delete`` drops
    the ref outright, discarding commits that live only on the remote. Classified
    on tokens, like its siblings.

      * ``--force`` / ``-f`` (bundled short flags too, ``-fv``).
      * ``--force-with-lease`` (``=...`` form included): safer — it refuses a
        stale overwrite — but it still discards the peer commits you *did* fetch,
        so it is denied and opted out of deliberately, not reached for by habit.
      * ``--delete`` / ``-d``.
      * a force refspec, ``+<src>[:<dst>]`` (``git push origin +main``).
    """
    sub, args = _git_subcommand(argv)
    if sub != "push":
        return None
    for a in args:
        if a in ("--force", "--delete"):
            return f"git push {a}"
        if a == "--force-with-lease" or a.startswith("--force-with-lease="):
            return "git push --force-with-lease"
        if a.startswith("-") and not a.startswith("--") and ("f" in a[1:] or a == "-d"):
            return "git push -f" if "f" in a[1:] else "git push --delete"
    return next(
        (
            "git push +<refspec>"
            for a in args
            if not a.startswith("-") and a.startswith("+") and len(a) > 1
        ),
        None,
    )


def _mutates_shared_checkout(argv: list[str]) -> str | None:
    """Label for a git op that writes the index, working tree, or HEAD — the
    state a checkout has exactly one of — else None. Read-only inspection is
    never labelled, and a handful of read-only forms of mutating subcommands are
    carved out (``commit --dry-run``, bare ``checkout``/``switch``, ``stash
    list``/``show``, ``apply --check``).
    """
    sub, args = _git_subcommand(argv)
    if sub not in _CHECKOUT_MUTATORS:
        return None
    if sub == "commit" and any(a in ("--dry-run", "-h", "--help") for a in args):
        return None
    if sub in ("checkout", "switch"):
        positional = [a for a in args if not a.startswith("-")]
        creating = any(a in ("-b", "-B", "-c", "-C") for a in args)
        if not positional and not creating and "--" not in args:
            return None  # bare checkout/switch prints the current branch
    if sub == "stash":
        action = next((a for a in args if not a.startswith("-")), None)
        if action in ("list", "show"):
            return None
    if sub == "apply" and "--check" in args:
        return None
    if sub == "branch":
        # Listing or creating a label touches neither the tree nor HEAD; only
        # force-moving a label somebody else has checked out does (the same
        # accident as a switch, wearing different clothes — 2026-08-03).
        if not any(a in ("-f", "--force", "-M", "-m") for a in args):
            return None
        return "git branch -f"
    return f"git {sub}"


def _has_short_flag(args: list[str], ch: str, value_taking: str = "") -> bool:
    """True if a short-flag cluster carries ``ch`` (so ``-am`` has ``a``), ignoring
    long flags (``--amend`` is not ``-a``). ``value_taking`` names short options
    that consume the rest of their cluster as a value, so scanning stops there:
    with ``value_taking="m"``, ``-mabc`` ("-m abc") does not count as carrying
    ``a`` — that ``a`` is inside the commit message, not a flag.
    """
    for a in args:
        if not (len(a) > 1 and a[0] == "-" and a[1] != "-"):
            continue
        for c in a[1:]:
            if c == ch:
                return True
            if c in value_taking:
                break  # the rest of the cluster is this option's value, not flags
    return False


def _sweeps_tree(pathspec: str) -> bool:
    """A pathspec that reaches past one named file — the whole tree, a parent, an
    absolute root, or git's ``:`` magic — so it can touch another agent's files.

    Normalised first so the trivially-equal spellings (``.``, ``./``, a trailing
    slash) collapse together; an absolute path or a ``..`` escape counts as
    sweeping because without the filesystem we cannot prove it names one file.
    """
    p = pathspec.strip()
    if p.startswith(":"):  # git pathspec magic: ':/', ':(glob)…', etc.
        return True
    norm = os.path.normpath(p)
    return norm in (".", "..", "*") or norm.startswith(("../", "/"))


# Options that take a value, so the positional right of them is that value, not a
# pathspec: `git commit -m .` has no pathspec — the `.` is the message.
_COMMIT_VALUE_OPTS = {
    "-m", "--message", "-F", "--file", "-C", "--reuse-message", "-c",
    "--reedit-message", "-t", "--template", "--author", "--date", "--fixup", "--squash",
}  # fmt: skip


def _pathspecs(args: list[str], value_opts: frozenset[str] | set[str] = frozenset()) -> list[str]:
    """The pathspecs in a subcommand's args: everything after a lone ``--``, else
    the positionals with the values of ``value_opts`` removed (so a ``-m`` message
    is not mistaken for a path).
    """
    if "--" in args:
        return args[args.index("--") + 1 :]
    out: list[str] = []
    skip = False
    for a in args:
        if skip:
            skip = False
            continue
        if a in value_opts:
            skip = True
            continue
        if a.startswith("-"):
            continue
        out.append(a)
    return out


def _own_paths_only(argv: list[str]) -> bool:
    """True if this mutating git op is confined to explicitly-named paths, so it
    is safe to run beside a peer in a shared checkout under trunk-off: it cannot
    stage, discard, or re-point another agent's work. A path-scoped
    ``commit``/``add``/``mv``/``rm`` qualifies.

    Does NOT qualify (denied whatever the trunk mode): anything that sweeps the
    whole tree (``add -A``/``.``, ``commit -a``, a sweeping pathspec), rewrites the
    branch tip (``commit --amend`` can orphan a peer's commit), moves HEAD or the
    branch (checkout/switch/reset/rebase/merge/pull/cherry-pick/revert/am,
    ``branch -f``), or discards the tree (stash/clean/restore). A directory
    pathspec (``add src/``) can still stage a peer's files under it — not tellable
    from a file without the filesystem, and accepted: the shared index is a known
    soft spot the deny message's explicit-paths recipe narrows.
    """
    sub, args = _git_subcommand(argv)
    if sub == "commit":
        if _has_short_flag(args, "a", value_taking="mFCct") or "--all" in args or "--amend" in args:
            return False
        return not any(_sweeps_tree(p) for p in _pathspecs(args, _COMMIT_VALUE_OPTS))
    if sub == "add":
        if (
            _has_short_flag(args, "A")
            or _has_short_flag(args, "u")
            or "--all" in args
            or "--update" in args
        ):
            return False
        paths = _pathspecs(args)
        return bool(paths) and not any(_sweeps_tree(p) for p in paths)
    if sub in ("mv", "rm"):
        paths = _pathspecs(args)
        return bool(paths) and not any(_sweeps_tree(p) for p in paths)
    return False


def _held_by_other(conn: sqlite3.Connection, resource: str, session_id: str) -> sqlite3.Row | None:
    row = conn.execute(
        "SELECT * FROM claims WHERE resource=? AND expires_at>? AND holder_session!=?",
        (resource, store._now(), session_id),
    ).fetchone()
    return row


def _holder_name(conn: sqlite3.Connection, row: sqlite3.Row) -> str:
    return store.display_name(store.get_session(conn, row["holder_session"]), row["holder_session"])


def _held_by_me(conn: sqlite3.Connection, resource: str, session_id: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM claims WHERE resource=? AND expires_at>? AND holder_session=?",
            (resource, store._now(), session_id),
        ).fetchone()
        is not None
    )


# Tools that write files. Bash is judged by ``writes_files``.
_WRITE_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch"})
# A shell command that writes without git: a redirect to a file (not ``2>&1`` or ``>/dev/null``),
# ``sed -i``, ``tee``, or a command whose job is to change files.
_SHELL_WRITE = re.compile(
    r"(?<![\d&>])>{1,2}(?!&)\s*(?!/dev/null)[^\s>&]"
    r"|\bsed\s+(?:-\S+\s+)*-\w*i"
    r"|\btee\b"
    r"|\b(?:rm|mv|cp|mkdir|rmdir|touch|chmod|ln|truncate|patch|dd)\s"
)


def writes_files(tool_name: str, tool_input: dict[str, Any]) -> bool:
    """True when this tool call can change files in the checkout: an edit tool, a git command
    that writes the index, tree or HEAD, or a shell command that writes a file (#56).

    A session that only reads and answers never matches, so it never blocks a peer.
    """
    if tool_name in _WRITE_TOOLS:
        return True
    if tool_name != "Bash":
        return False
    command = str(tool_input.get("command") or "")
    return bool(_SHELL_WRITE.search(command)) or any(
        _mutates_shared_checkout(argv) for argv in _argvs(command)
    )


def _sharers(conn: sqlite3.Connection, me: Actor, cwd: str | None = None) -> list[sqlite3.Row]:
    """The live peers standing in the *same* working tree as ``me`` that have written there.
    cwd is what says which checkout; project can't (it collapses worktrees). An actor without
    a cwd tells us nothing, so it is not treated as sharing anyone's tree.

    A peer that has only read (it answered questions, ran ``git log``) has nothing in the tree
    for a git command to reach, so it is not a sharer (#56).

    ``cwd`` names the folder the command acts on when that is not the session's own (a
    ``cd <dir> &&`` or ``git -C <dir>``), so a commit in a worktree is judged by that worktree
    (#29).
    """
    if not me.cwd:
        return []
    mine = tree_root(cwd or me.cwd)
    return [
        p
        for p in store.active_sessions(conn, project=me.project, exclude=me.session_id)
        if p["cwd"] and p["wrote_at"] and tree_root(p["cwd"]) == mine
    ]


# Ops that move the branch tip but leave other agents' *files* alone while no tracked file
# has uncommitted changes. checkout/switch/``branch -f`` are not here: they change which
# branch a peer's next commit lands on, clean tree or not (2026-08-03).
_TIP_MOVERS = frozenset({"reset", "rebase", "merge", "pull", "cherry-pick", "revert", "am"})


def _tracked_tree_clean(cwd: str | None) -> bool:
    """True only when ``git status`` ran and shows no staged or unstaged change to a
    tracked file. Any failure counts as not clean, so the guard falls back to deny (#55).
    """
    if not cwd:
        return False
    try:
        out = subprocess.run(
            ["git", "-C", cwd, "status", "--porcelain", "--untracked-files=no"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0 and not out.stdout.strip()


def _tip_move_is_safe(tree: str | None, argv: list[str]) -> bool:
    """A reset/rebase/merge/pull/cherry-pick/revert/am with nothing uncommitted to lose.

    Presence alone is not a conflict (#55): with a clean tracked tree the move rewrites
    commits only, and no peer has files at stake. Commit authorship cannot tell the
    caller's commits from a peer's here, since every agent commits as the same git user,
    so a clean tree is the one test the guard can make.
    """
    sub, _ = _git_subcommand(argv)
    return sub in _TIP_MOVERS and _tracked_tree_clean(tree)


def _deny_push(conn: sqlite3.Connection, me: Actor, command: str) -> str | None:
    if not _is_push(command):
        return None
    if config.push_mode(me.cwd, me.project_name) == "manual":
        return None  # this project opted out of the push guard (.cabildo/config.toml)
    resource = f"push:{me.project_name}"
    row = _held_by_other(conn, resource, me.session_id)
    if row:
        note = f" ({row['note']})" if row["note"] else ""
        return (
            f"cabildo: {_holder_name(conn, row)} holds the lock `{resource}`{note}, "
            f"expiring in {round(row['expires_at'] - store._now())}s. Pushing now could "
            "clobber their in-flight work. Wait, or message them via `send`; take the "
            "lock with `claim` once it is free."
        )
    # Nobody else holds the lock — but an unlocked push is still a race the
    # moment another agent is live here. Two agents that both fetched the same
    # tip both believe they are fast-forwarding; the loser then reaches for
    # rebase, revert or force-push, and *that* is what eats commits. The daemon
    # already runs one intent at a time, which is the ordering nobody can get
    # right by hand, so send them there rather than letting them find out.
    if _held_by_me(conn, resource, me.session_id):
        return None  # you took the lock: peers are the ones denied
    peers = store.active_sessions(conn, project=me.project, exclude=me.session_id)
    if not peers:
        return None  # alone: push is nobody's business but yours
    who = ", ".join(store.display_name(p) for p in peers[:5])
    return (
        f"cabildo: {len(peers)} other agent(s) live on {me.project_name} ({who}) — "
        "a direct push races them. Queue it instead; the daemon fetches, rebases "
        "onto the target, runs the repo's gate, pushes, and verifies against the "
        "remote, one intent at a time:\n"
        f'    request(action="push", params={{"cwd": "{me.cwd or me.project}", '
        '"target": "<branch you are pushing on, e.g. main>"})\n'
        "It pushes commits and never decides what to commit, so commit first and "
        "leave no tracked changes behind. It DMs you the result. If you really "
        f"must push by hand, take `{resource}` with `claim` first — that denies "
        "the others and makes the rebase yours to own."
    )


def _deny_force_push(me: Actor, command: str) -> str | None:
    """Deny a force/delete push. Denied by default whether or not a peer is live:
    it destroys committed work on the remote, which no fetch+rebase can bring
    back, so it is dangerous even to a lone agent. A repo opts out with
    ``[destructive].mode = "off"`` — the same switch that governs working-tree
    discards, because a force-push is the remote-side member of that family.
    """
    label = next((lbl for argv in _argvs(command) if (lbl := _force_pushes(argv))), None)
    if label is None:
        return None
    if config.destructive_mode(me.cwd, me.project_name) == "off":
        return None  # this project opted out (.cabildo/config.toml)
    return (
        f"cabildo: `{label}` rewrites or deletes a ref on the remote, discarding commits "
        f"that live only there — including a peer's already-pushed work, which no "
        f"fetch+rebase can bring back. Recover a rejected push the non-destructive way "
        f"instead:\n"
        f"    git fetch origin && git rebase origin/<branch> && git push origin HEAD:<branch>\n"
        f"If you genuinely must rewrite the remote (e.g. your own feature branch), opt out "
        f'per-repo with `[destructive].mode = "off"` in .cabildo/config.toml.'
    )


_NO_VERIFY_SUBCOMMANDS = frozenset({"commit", "push", "merge", "cherry-pick", "am", "rebase"})


def _skips_hooks(argv: list[str]) -> str | None:
    """Label for a git command that skips the repo's git hooks, else None.

    ``--no-verify`` on commit, push, merge, cherry-pick, am or rebase, and ``commit -n``
    (git's short form of it; on ``push`` ``-n`` is a dry run, so it does not count).
    """
    sub, args = _git_subcommand(argv)
    if sub not in _NO_VERIFY_SUBCOMMANDS:
        return None
    if "--no-verify" in args:
        return f"git {sub} --no-verify"
    if sub == "commit" and _has_short_flag(args, "n", value_taking="mFCct"):
        return "git commit -n"
    return None


def _deny_no_verify(me: Actor, command: str) -> str | None:
    """Deny a commit or push that skips the repo's git hooks.

    The hooks and CI are the check. A skipped hook does not remove the failure, it moves it
    to the next agent or to the pipeline. Denied whether or not a peer is live. A repo opts
    out with ``[verify].mode = "off"``.
    """
    label = next((lbl for argv in _argvs(command) if (lbl := _skips_hooks(argv))), None)
    if label is None:
        return None
    if config.verify_mode(me.cwd, me.project_name) == "off":
        return None  # this project opted out (.cabildo/config.toml)
    return (
        f"cabildo: `{label}` skips the repo's git hooks. The hooks and CI are the check, so "
        "fix what the hook reports, then run the command again without the flag. If the "
        "hook itself is wrong, tell the human; do not skip it. A repo can opt out with "
        '`[verify].mode = "off"` in .cabildo/config.toml.'
    )


def _deny_destructive_git(me: Actor, command: str) -> str | None:
    """Deny a working-tree-destroying git op (``reset --hard``, ``clean -f``, a
    discarding ``checkout``/``restore``, a tree-wide ``stash``). Denied whether or
    not a peer is here — it discards uncommitted work an autonomous agent cannot
    bring back, dangerous even to a lone tree. A repo opts out with
    ``[destructive].mode = "off"``. (A peer sharing the tree is caught by the
    shared-checkout rule for every *other* mutating op too; this one fires
    regardless, because the discard is irrecoverable on its own.)
    """
    found = next((d for argv in _argvs(command) if (d := _destroys_tree(argv))), None)
    if found is None:
        return None
    if config.destructive_mode(me.cwd, me.project_name) == "off":
        return None  # this project opted out (.cabildo/config.toml)
    return (
        f"cabildo: `{found.label}` {found.reach}. An autonomous agent should not throw away "
        f"changes it cannot bring back. {found.instead} If you really mean it, opt out "
        'per-repo with `[destructive].mode = "off"` in .cabildo/config.toml.'
    )


def _deny_shared_checkout(conn: sqlite3.Connection, me: Actor, command: str) -> str | None:
    """Deny a git op that writes the index, working tree, or HEAD while another
    agent shares this exact checkout.

    A checkout has one index, one working tree, one HEAD. Two agents standing in
    it collide on all three: one stages or commits the other's half-written
    files, or moves the branch under them so the next commit lands on a branch
    nobody chose — which happened three times in this repo's own fleet on
    2026-08-03, once pushing three commits of unrelated work onto someone else's
    feature branch before anyone noticed.

    How to avoid that depends on the project's trunk mode (#35):

      * ``[trunk].mode = "guard"`` — the lane workflow: work belongs on a branch
        in its own tree, so *any* mutating git in the shared checkout is denied
        and pointed at ``git worktree add``.
      * off (the default) — the trunk-based flow: everyone commits their own
        files straight on the shared branch, so a path-scoped ``add``/``commit``/
        ``mv``/``rm`` is exactly right and must be allowed. Only the ops that
        reach *other* agents' work are denied — staging or discarding the whole
        tree (``add -A``/``.``, ``commit -a``, ``stash``, ``clean``, ``restore``)
        or moving HEAD/the branch under them (``checkout``/``switch``/``reset``/
        ``rebase``/``merge``/``branch -f`` …).
    """
    mutators = [(argv, lbl) for argv in _argvs(command) if (lbl := _mutates_shared_checkout(argv))]
    if not mutators or not me.cwd:
        return None
    # Each op is judged by the tree it acts on (-C / cd), not only by the session's own folder.
    hits: list[tuple[list[str], str, str, list[sqlite3.Row]]] = []
    for argv, lbl in mutators:
        tree = _commit_dir(argv, command, me.cwd)
        sharers = _sharers(conn, me, tree)
        if sharers:
            hits.append((argv, lbl, tree, sharers))
    if not hits:
        return None
    sharers = hits[0][3]
    who = ", ".join(store.display_name(p) for p in sharers[:5])

    if config.trunk_mode(me.cwd, me.project_name) == "guard":
        label = hits[0][1]
        return (
            f"cabildo: `{label}` writes the index, working tree, or HEAD that you share with "
            f"{len(sharers)} other agent(s) who wrote here ({who}) in this one checkout — it can stage their "
            f"half-written files, wipe their uncommitted work, or move the branch under them. "
            f"Work in your own tree instead:\n"
            f"    git worktree add ../wt-<name> -b <name>\n"
            f"then run it there (Claude Code: the EnterWorktree tool does this in one call)."
        )

    # trunk-off: a commit of your own explicit paths on the shared branch is the
    # intended flow; deny only the ops that reach the other agents' work.
    bad = next(
        (
            (lbl, shared)
            for (argv, lbl, tree, shared) in hits
            if not _own_paths_only(argv) and not _tip_move_is_safe(tree, argv)
        ),
        None,
    )
    if bad is None:
        return None
    label, sharers = bad
    who = ", ".join(store.display_name(p) for p in sharers[:5])
    return (
        f"cabildo: `{label}` reaches the index, working tree, or HEAD that you share with "
        f"{len(sharers)} other agent(s) who wrote here ({who}) in this one checkout — it stages or discards "
        f"everyone's files, or moves the branch under them. With trunk mode off the flow here "
        f"is to commit only your own files on this branch: stage explicit paths "
        f"(never `git add -A` or `git add .`) and commit them —\n"
        f"    git add <your paths> && git commit -m '…'\n"
        f"For a branch switch, reset, rebase, or stash, take your own tree instead:\n"
        f"    git worktree add ../wt-<name>\n"
        f"then run it there (Claude Code: the EnterWorktree tool does this in one call)."
    )


def _commits(argv: list[str]) -> bool:
    """True if this git argv *writes* a commit (``git commit`` that is not a
    ``--dry-run`` or a help invocation). ``--amend`` still rewrites the branch
    tip, so it counts. Classified on tokens, like its siblings: ``git commit``
    inside a quoted message (``git log --grep "git commit"``) is never a git
    commit argv, so it never matches.
    """
    sub, args = _git_subcommand(argv)
    if sub != "commit":
        return False
    return not any(a in ("--dry-run", "-h", "--help") for a in args)


def _current_branch(root: str) -> str | None:
    """The branch checked out at ``root``, or None on a detached HEAD, a
    non-repo, or any git error. Best-effort and never raises — a guard that
    cannot read the branch must fall through, not block every commit.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", root, "symbolic-ref", "--quiet", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    name = proc.stdout.strip()
    return name or None


def _dash_c_dir(argv: list[str]) -> str | None:
    """The directory a ``git -C <path>`` argv operates in, or None. Git applies
    multiple ``-C`` cumulatively; the common case is one and the last wins.
    """
    path: str | None = None
    i = 1
    while i < len(argv) - 1:
        if argv[i] == "-C":
            path = argv[i + 1]
            i += 2
            continue
        i += 1
    return path


def _lone_cd_target(command: str) -> str | None:
    """If the command chain contains exactly one ``cd <path>``, that path; else
    None. A single ``cd`` sets the cwd for the git that follows; two are
    ambiguous, so we fall back to the session cwd rather than guess.
    """
    cds = [argv[1] for argv in _argvs(command) if len(argv) >= 2 and argv[0] == "cd"]
    return cds[0] if len(cds) == 1 else None


def _commit_dir(argv: list[str], command: str, default: str) -> str:
    """Where a ``git commit`` actually runs: its own ``-C <path>``, else a lone
    ``cd <path>`` in the chain, else the session's cwd. A relative path resolves
    against the session cwd. This is the fix for the guard judging a commit by
    where the SESSION was launched (the main checkout, on ``main``) instead of
    where the command targets (a lane worktree) — which blocked legitimate
    commits on a lane from a session rooted in main.
    """
    target = _dash_c_dir(argv) or _lone_cd_target(command) or default
    if not os.path.isabs(target):
        target = os.path.normpath(os.path.join(default, target))
    return target


def _deny_commit_on_trunk(me: Actor, command: str) -> str | None:
    """Deny an agent committing directly on a protected trunk branch
    (``main``/``master``, or ``[trunk].names``).

    The daemon advances ``origin/main`` from lanes and deliberately never
    force-updates a checked-out branch, so it can only *fast-forward* a local
    trunk — which is impossible the moment that trunk carries its own commits.
    A commit made straight on local ``main`` therefore diverges it from origin
    and drifts one commit further per push to origin, until ff can no longer
    reconcile it and the only way back is a history rewrite. Stopping the commit
    is the one cheap point in that sequence; every later fix (reset, rebase,
    force-push) destroys more than the divergence did.

    So the guard is off by default — a plain commit on ``main`` is the ordinary
    trunk-based flow — and a repo that runs the daemon-advances-origin/main model
    opts in with ``[trunk].mode = "guard"``. Where on, the intended workflow is
    the escape hatch: branch, commit on the lane, push it to origin from there.
    """
    if not me.cwd or config.trunk_mode(me.cwd, me.project_name) != "guard":
        return None
    trunk = config.trunk_names(me.cwd, me.project_name)
    # Judge each commit by the branch of the directory it ACTUALLY targets (its
    # -C/cd, else the session cwd) — not by where the session was launched. A
    # commit on a lane worktree is fine even from a session rooted in main.
    for argv in _argvs(command):
        if not _commits(argv):
            continue
        root = tree_root(_commit_dir(argv, command, me.cwd))
        if not root:
            continue
        branch = _current_branch(root)
        if branch is None or branch not in trunk:
            continue
        return (
            f"cabildo: committing directly on `{branch}` in {root} diverges your "
            f"local trunk from origin. The daemon advances origin/{branch} from "
            f"lanes and can only fast-forward a local trunk, never rewrite one that "
            f"carries its own commits — so this commit strands {branch} and it "
            f"drifts further behind every push to origin until ff can no longer "
            f"reconcile it. Work on a lane and push it to origin, leaving {branch} a "
            f"ref the daemon keeps current:\n"
            f"    git switch -c <lane>   # or an isolated tree: git worktree add ../wt-<lane> -b <lane>\n"
            f"    …commit on <lane>, then queue the push to origin:\n"
            f'    request(action="push", params={{"cwd": "{root}", "target": "{branch}"}})\n'
            f'Opt out per-repo with `[trunk].mode = "off"` in .cabildo/config.toml.'
        )
    return None


def deny_notebook_write(tool_input: dict[str, Any]) -> str | None:
    """Deny a direct write to a notebook that a live Jupyter runner serves.

    The user has the notebook open in JupyterLab. A write to the file replaces the shared
    document and loses what they typed in the last second, so edits go through the cell tools.
    ``[jupyter] guard = false`` in the machine-wide config turns this off.
    """
    path = str(tool_input.get("notebook_path") or tool_input.get("file_path") or "")
    if not path.endswith(".ipynb"):
        return None
    if config.jupyter_table().get("guard") is False:
        return None
    from . import jupyter

    target = Path(path).expanduser().resolve()
    for name, cwd in jupyter.live_roots():
        if target.is_relative_to(cwd):
            return (
                f"{target.name} is served by the Jupyter runner {name!r}: the user may have it "
                "open, and writing the file would erase their last edits. Use jupyter_edit_cell, "
                "jupyter_insert_cell, jupyter_delete_cell or jupyter_run_cell "
                f"(runner={name!r}, notebook={str(target.relative_to(cwd))!r})."
            )
    return None


class Denial(NamedTuple):
    """A denied tool call: the rule that denied it, and the reason the agent is shown."""

    rule: str
    reason: str


def deny_question(conn: sqlite3.Connection, session_id: str) -> str | None:
    """Why this session must not ask the operator a question, or None when it may (ATTN-10).

    A session that another agent started asks its creator. Else a session whose role declares
    roles to ask, and not ``person``, asks those.
    """
    parent = (os.environ.get("CABILDO_PARENT") or "").strip()  # set by an older cabildo
    try:
        from . import creation_store

        if creation_store.creator_of(conn, session_id):
            parent = creation_store.asks(conn, session_id)
            if not parent:
                creation_store.tell_operator_once(conn, session_id)
                return None
    except Exception:  # a broken musil must not stop the hook (REL-13)
        pass
    if parent and parent != store.HUMAN_SESSION:
        return (
            f"Do not ask the person: session {parent} created you. Call the cabildo `send` tool "
            f'with to="{parent}" and your question (end it with ?), and keep working on what '
            "does not need the answer."
        )
    row = store.get_session(conn, session_id)
    if row is None or not row["role"]:
        return None
    from . import config

    spec = config.resolve_role(row["role"], row["cwd"], row["project_name"])
    if spec is None or not spec.asks or any(a.role == "person" for a in spec.asks):
        return None
    targets = "; ".join(f"{a.role}: {a.about}" for a in spec.asks)
    return (
        f"Do not ask the person: your role asks other roles ({targets}). Call the cabildo "
        "`send_to_role` tool with question=true, and keep working on what does not need the answer."
    )


def deny_decision(
    conn: sqlite3.Connection,
    session_id: str,
    tool_name: str,
    tool_input: dict[str, Any],
) -> Denial | None:
    """The denial for this tool call, or None to fall through. Never raises —
    a guard that crashes must not take the session down with it. Only Bash is
    gated now: file writes (Edit/Write/apply_patch) are coordinated by isolating
    agents in their own worktrees, not by a per-file lease.
    """
    if tool_name == "AskUserQuestion":
        reason = deny_question(conn, session_id)
        return Denial("question", reason) if reason else None
    if tool_name in _WRITE_TOOLS and (reason := deny_notebook_write(tool_input)):
        return Denial("notebook-write", reason)
    row = store.get_session(conn, session_id)
    if row is None or not row["project"]:
        return None
    me = Actor.from_row(row)
    if tool_name == "Bash" and me.project_name:
        command = tool_input.get("command") or ""
        return deny_git_decision(conn, me, command)
    return None


def deny_reason(
    conn: sqlite3.Connection,
    session_id: str,
    tool_name: str,
    tool_input: dict[str, Any],
) -> str | None:
    """Reason to deny this tool call, or None to fall through (see ``deny_decision``)."""
    found = deny_decision(conn, session_id, tool_name, tool_input)
    return found.reason if found else None


def deny_git_decision(conn: sqlite3.Connection, me: Actor, command: str) -> Denial | None:
    """The git-collision verdict for a shell command, with the rule that gave it, or None.
    Shared by the PreToolUse hook (``deny_decision`` builds the actor from a session row) and
    the git-hook CLI (which synthesises the actor), so a plain `git` in a terminal is judged
    by exactly the same rules as one issued as a tool call.
    """
    checks = (
        ("force-push", lambda: _deny_force_push(me, command)),
        ("no-verify", lambda: _deny_no_verify(me, command)),
        ("push", lambda: _deny_push(conn, me, command)),
        ("destructive-git", lambda: _deny_destructive_git(me, command)),
        ("commit-on-trunk", lambda: _deny_commit_on_trunk(me, command)),
        ("shared-checkout", lambda: _deny_shared_checkout(conn, me, command)),
    )
    for rule, check in checks:
        if reason := check():
            return Denial(rule, reason)
    return None


def deny_git(conn: sqlite3.Connection, me: Actor, command: str) -> str | None:
    """The reason to deny a shell command, or None (see ``deny_git_decision``)."""
    found = deny_git_decision(conn, me, command)
    return found.reason if found else None


def resolve_actor(conn: sqlite3.Connection, cwd: str | None = None) -> Actor:
    """The Actor for a git-hook invocation, which has no hook JSON to carry an
    id. Mirrors ``mcp_server._me``'s priority — CABILDO_TAG, then
    CABILDO_SESSION_ID, then the claude-pid ancestry walk — binding to that
    session's row when one is found. Otherwise a *human* actor: a bare terminal
    with no cabildo session, identified by the shared ``store.HUMAN_SESSION`` id
    (never None, never a real session, so the push lock's ``holder_session != ?``
    sees it as an outsider racing the live peers), whose ``project`` is the main
    repo root
    (``git_project`` — the same value sessions store, NOT the worktree root), and
    whose ``cwd`` is the worktree it actually stands in (``tree_root``).

    Honest about the residual: an interactive agent's own git binds here only via
    the pid walk (a guess, since CABILDO_TAG is set only for daemon-spawned
    agents and CABILDO_SESSION_ID is never set for Claude), and a human running
    git in a shell descended from a `claude` process is misattributed to that
    session. Never raises — a git hook that cannot resolve an actor must fall
    through to the human default, not abort the git op.
    """
    base = cwd or os.environ.get("CABILDO_PROJECT_DIR") or os.getcwd()

    def _row_actor(sid: str | None) -> Actor | None:
        if not sid:
            return None
        row = store.get_session(conn, sid)
        return Actor.from_row(row) if row is not None else None

    tag = os.environ.get("CABILDO_TAG")
    if tag and (actor := _row_actor(store.session_for_tag(conn, tag))):
        return actor
    explicit = (os.environ.get("CABILDO_SESSION_ID") or "").strip()
    if explicit and (actor := _row_actor(explicit if store.get_session(conn, explicit) else None)):
        return actor
    try:
        pid = resolve_claude_pid()
    except Exception:
        pid = 0
    if pid and (actor := _row_actor(store.session_for_pid(conn, pid))):
        return actor

    root, name = git_project(base)
    return Actor(
        session_id=store.HUMAN_SESSION,
        cwd=tree_root(base),
        project=root,
        project_name=name,
        handle=store.HUMAN_HANDLE,
    )
