"""What the daemon is allowed to do, and how.

Every action is an explicit entry in ACTIONS. There is no generic "run this
command" action and there never should be: an agent that could name the command
would make the daemon a remote shell for anything that can write to the DB.
Agents choose an action and supply typed params; the code here decides what
actually runs.

Handlers take (params, ctx) and return a result dict. They must not raise for
ordinary failure — a failed push is data, not an exception. They may raise for
programmer error; the daemon catches and records that too.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

GIT_TIMEOUT = 120
# The gate is the referee: it can run a whole test suite, so it gets room.
GATE_TIMEOUT = 1800
# Repo-owned, not requester-supplied. The agent asking to push does not get to
# choose the thing that judges it.
GATE_PATH = ".cabildo/gate.sh"
# gate.sh and provision.sh are run with these env vars set, so a repo can scope
# its work to what a push changes instead of gating every project (issue #17):
#   CABILDO_BASE_REF       ref this push is diffed against (e.g. origin/main)
#   CABILDO_HEAD           the worktree's resolved HEAD sha
#   CABILDO_CHANGED_FILES  newline-separated repo-relative paths this push adds
# e.g. a moon repo's gate can run `moon run :check --affected` off these; cabildo
# stays tool-agnostic and never assumes moon. See _affected_env.
#
# Optional repo-owned env setup, run after rebase and before the gate so a fresh
# worktree is provisioned before it is judged (issue #18). Idempotent by contract.
PROVISION_PATH = ".cabildo/provision.sh"
# An isolated push leaves a dirty tree, so the shared-checkout rule can deny the pull.
_UPDATE_AFTER_ISOLATION = (
    "`git pull --rebase --autostash` (denied while another agent has written in this "
    "checkout and it has uncommitted changes)"
)

# Worktrees live beside the repo, never inside it: a worktree under the repo
# shows up in its own status and gets swept into someone's `git add`, which is
# the exact failure this is meant to end.
WORKTREE_DIRNAME = ".agent-worktrees"

if TYPE_CHECKING:
    from .wake_model import Wake


@dataclass
class Ctx:
    """Daemon-level settings. Deliberately not reachable from intent params —
    an agent must not be able to talk the daemon into pushing, spawning, or
    raising its own budget.
    """

    worker: str
    allow_push: bool = False
    allow_spawn: bool = False
    # Ingest opted-in sessions' transcripts into transcript_messages each pass.
    # Off by default: recording conversation text is a decision the operator makes
    # at start (--save-messages), then each project opts in via [record] messages.
    save_messages: bool = False
    max_agents: int = 3
    # How deep spawn chains may go: human→agent is depth 1, that agent's helper
    # is depth 2. The limit exists because delegation compounds — every level
    # multiplies the burn and divides the accountability.
    max_depth: int = 2
    # Weighted-token ceiling for the trailing window; 0 disables the throttle.
    budget: float = 0.0
    budget_days: float = 7.0
    # Seconds a queued intent may wait before the daemon refuses it instead of
    # running it. A request is a snapshot of a moment: the branch it wanted to
    # push on has moved, the agent that asked is gone, and nobody is watching the
    # result. Draining a week-old queue on startup is how a daemon does damage
    # while technically doing what it was told. 0 disables the ceiling.
    max_intent_age: float = 2 * 3600.0
    log: Callable[[str], None] = lambda _m: None


class Reject(Exception):
    """The request is not valid or not safe. Terminal, not retryable."""


# --------------------------------------------------------------------------- #
# Subprocess helpers
# --------------------------------------------------------------------------- #
def run(
    args: list[str],
    cwd: str,
    timeout: int = GIT_TIMEOUT,
    env: dict[str, str] | None = None,
    nice: int = 0,
) -> tuple[int, str]:
    """Run argv (never a shell string) and return (rc, combined output). `env`
    adds/overrides variables on top of the inherited environment (used to hand
    the gate the affected-file set, issue #17). `nice` raises the child's niceness, so
    it, and what it starts, yield to interactive work.
    """
    if nice and (tool := shutil.which("nice")):  # not preexec_fn: it is unsafe beside threads
        args = [tool, "-n", str(nice), *args]
    try:
        p = subprocess.run(
            args,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            # Keep the daemon's own git out of the agents' interactive auth.
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})},
        )
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s: {shlex.join(args)}"
    except FileNotFoundError as e:
        return 127, str(e)
    return p.returncode, (p.stdout + p.stderr).strip()


_gate_slots: threading.Semaphore | None = None
_gate_slots_lock = threading.Lock()


@contextlib.contextmanager
def _gate_slot(ctx: Ctx) -> Iterator[float]:
    """Hold one of ``[push].max_gates`` slots while a push provisions and runs its gate.

    The limit is read once, when the first push needs it; a change takes a daemon reload. A
    push that has to wait says so in the log. It yields the seconds it waited.
    """
    global _gate_slots
    from . import config  # local: actions.py stays importable headless

    with _gate_slots_lock:
        if _gate_slots is None:
            _gate_slots = threading.Semaphore(config.push_gates())
        slots = _gate_slots
    waited = 0.0
    if not slots.acquire(blocking=False):
        ctx.log("  waiting for a free gate slot")
        t0 = time.monotonic()
        slots.acquire()
        waited = _since(t0)
    try:
        yield waited
    finally:
        slots.release()


def _since(t0: float) -> float:
    """Seconds since a ``time.monotonic()`` reading, to one decimal."""
    return round(time.monotonic() - t0, 1)


def git(args: list[str], cwd: str, timeout: int = GIT_TIMEOUT) -> tuple[int, str]:
    return run(["git", *args], cwd, timeout)


def _affected_env(root: str, base_ref: str) -> dict[str, str]:
    """The affected-file set handed to the provision + gate scripts so a repo can
    scope its work to what this push changes instead of gating every project
    (issue #17). The gate stays a black box: cabildo does not know or assume moon;
    it just exposes the facts a `moon run :check --affected` (or any other scoping)
    needs:

      CABILDO_BASE_REF       the ref this push is diffed against (remote/target)
      CABILDO_HEAD           the worktree's resolved HEAD sha
      CABILDO_CHANGED_FILES  newline-separated repo-relative paths this push adds

    Computed after the rebase, so the diff is exactly this push's commits. A failed
    diff yields the refs with an empty file list, so a gate can fall back to its
    own detection rather than mistaking "no info" for "nothing changed".
    """
    _, head = git(["rev-parse", "HEAD"], root)
    rc, out = git(["diff", "--name-only", f"{base_ref}...HEAD"], root)
    return {
        "CABILDO_BASE_REF": base_ref,
        "CABILDO_HEAD": head.strip(),
        "CABILDO_CHANGED_FILES": out.strip() if rc == 0 else "",
    }


# --------------------------------------------------------------------------- #
# push
# --------------------------------------------------------------------------- #
_DOCUMENT_RE = re.compile(r"^(product/|docs/)|\.md$")


def documents_only(params: dict[str, Any]) -> bool:
    """Whether the push of ``params`` changes only ``product/``, ``docs/`` or ``*.md``.

    False when it cannot be read or changes nothing. ``.cabildo/gate.sh`` of this repo has
    the same pattern (REL-16).
    """
    cwd = params.get("cwd")
    remote, target = params.get("remote", "origin"), params.get("target", "main")
    if not isinstance(cwd, str) or not os.path.isdir(cwd):
        return False
    rc, out = git(["diff", "--name-only", f"{remote}/{target}...HEAD"], cwd)
    files = out.split("\n") if rc == 0 else []
    files = [f for f in files if f.strip()]
    return bool(files) and all(_DOCUMENT_RE.search(f) for f in files)


_CONFLICT_RE = re.compile(r"^CONFLICT \([^)]*\): Merge conflict in (.+)$", re.MULTILINE)


def _conflict_owners_hint(root: str, rebase_output: str, exclude_session: str | None) -> str:
    """A one-line pointer to the peers whose active file claims overlap the
    conflicting files, so the requester knows whom to coordinate with rather than
    guessing. Empty when nothing overlaps. Best-effort: never raises, because a
    push already failed and this only enriches the message.
    """
    try:
        files = _CONFLICT_RE.findall(rebase_output)
        if not files:
            return ""
        from . import store

        with store.connect() as conn:
            holders = store.file_claim_holders(conn, root, files, exclude_session=exclude_session)
        if not holders:
            return ""
        who = ", ".join(f"{h['holder']} on {h['resource']}" for h in holders[:5])
        return f"\n\nThis overlaps work peers hold: {who}. Coordinate via `send` before retrying."
    except Exception:
        return ""


def push(params: dict[str, Any], ctx: Ctx) -> dict[str, Any]:
    """Serialised fetch → rebase → gate → push for one worktree.

    Only commits are pushed: the daemon never stages or commits for you. What is
    in your tree but uncommitted is yours to resolve, and a robot guessing at it
    is how another agent's work gets destroyed.
    """
    cwd = params.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        raise Reject("params.cwd is required")
    if not os.path.isdir(cwd):
        raise Reject(f"cwd does not exist: {cwd}")
    # A project on push.mode = "manual" has opted out of cabildo's push path
    # entirely. The guard already stops routing its agents here (guard._deny_push
    # returns None), but a push can still reach the daemon another way: a stale
    # queue entry from before the opt-in, or a hand-filed request. Refuse it here
    # too, so "manual" means the daemon never pushes for this repo, not just that
    # the guard stops suggesting it.
    from . import config  # local: actions.py stays importable headless

    if config.push_mode(cwd) == "manual":
        raise Reject(
            f"push.mode is 'manual' for {cwd} — this project opted out of "
            "cabildo's push path, so the daemon will not push for it. Push by "
            "hand (take the push lock with `claim` first if peers are live). "
            "Set [push].mode = 'auto' in .cabildo/config.toml to re-enable it."
        )
    target = params.get("target", "main")
    remote = params.get("remote", "origin")
    for name, val in (("target", target), ("remote", remote)):
        # These reach a command line; keep them boring.
        if (
            not isinstance(val, str)
            or not val.replace("-", "").replace("_", "").replace("/", "").isalnum()
        ):
            raise Reject(f"params.{name} must be a plain ref name, got {val!r}")

    refusal = _push_rate_refusal(params.get("_from_session"), target, cwd)
    if refusal:
        raise Reject(refusal)

    steps: list[dict[str, Any]] = []

    def step(name: str, rc: int, out: str) -> bool:
        steps.append({"step": name, "rc": rc, "out": out[-4000:]})
        ctx.log(f"  {name}: rc={rc}")
        return rc == 0

    rc, root = git(["rev-parse", "--show-toplevel"], cwd)
    if rc != 0:
        raise Reject(f"not a git repository: {cwd}")
    root = root.strip()

    rc, branch = git(["rev-parse", "--abbrev-ref", "HEAD"], root)
    branch = branch.strip()

    # 1. Uncommitted tracked changes. Only commits are pushed, and only *tracked* changes
    #    could end up in a commit; an untracked scratch file blocks nothing. In a shared
    #    checkout another agent's unfinished work is almost always there, and neither
    #    refusing the push nor gating it with that work on disk is right (#50). So the
    #    rebase, the gate and the push run in a checkout the daemon owns, holding the
    #    committed HEAD and nothing else. The requester's tree is not touched.
    rc, out = git(["status", "--porcelain"], root)
    if rc != 0:
        return _fail("could not read git status", steps)
    tracked = [ln for ln in out.splitlines() if not ln.startswith("??")]
    untracked = [ln for ln in out.splitlines() if ln.startswith("??")]
    origin_root = root
    isolated = False
    if tracked:
        rc, head = git(["rev-parse", "HEAD"], root)
        iso, why = _isolated_checkout(root, head.strip()) if rc == 0 else (None, head)
        if iso is None:
            return _fail(
                f"could not make a checkout of the committed HEAD to gate in:\n{why}", steps
            )
        root, isolated = iso, True
        step(
            "isolate",
            0,
            f"{len(tracked)} uncommitted tracked change(s) in {origin_root} left alone; "
            f"rebase, gate and push run on {head.strip()[:12]} in {iso}\n"
            + "\n".join(tracked)[:1500],
        )
    else:
        step(
            "status",
            0,
            f"clean ({len(untracked)} untracked file(s) ignored)" if untracked else "clean",
        )

    # 2. Fetch.
    fetch_rc, fetch_out = _fetch(git, remote, target, root)
    if not step("fetch", fetch_rc, fetch_out):
        why = f"fetch {remote}/{target} failed"
        if _network_failure(fetch_out):
            why += (
                f": network error, tried {len(_FETCH_PAUSES) + 1} times. Your code is not the "
                "cause; queue the push again when the network is back"
            )
        return _fail(why, steps)

    rc, ahead = git(["rev-list", "--count", f"{remote}/{target}..HEAD"], root)
    if rc == 0 and ahead.strip() == "0":
        if params.get("_requeued"):
            return _already_pushed(root, remote, target, branch, steps)
        return {
            "ok": True,
            "pushed": False,
            "reason": f"nothing to push — HEAD has no commits beyond {remote}/{target}",
            "branch": branch,
            "steps": steps,
        }

    # 3. Rebase. On conflict, abort and hand it back: an automated conflict
    #    resolution is a guess, and guessing here silently rewrites someone's work.
    t0 = time.monotonic()
    rc, out = git(["rebase", f"{remote}/{target}"], root)
    steps.append({"step": "rebase", "rc": rc, "out": out[-4000:], "s": _since(t0)})
    if rc != 0:
        git(["rebase", "--abort"], root)
        return _fail(
            f"rebase onto {remote}/{target} conflicted — aborted, your branch is "
            f"untouched. Resolve it yourself:\n{out[:2000]}"
            + _conflict_owners_hint(root, out, params.get("_from_session")),
            steps,
        )
    # Verify the rebase did what it claims: rc=0 covers "rebased" and "did
    # nothing" alike, and pushing un-rebased work is how two heads reach main.
    anc_rc, _ = git(["merge-base", "--is-ancestor", f"{remote}/{target}", "HEAD"], root)
    steps.append(
        {
            "step": "verify-rebase",
            "rc": anc_rc,
            "out": f"{remote}/{target} {'is' if anc_rc == 0 else 'is NOT'} an ancestor of HEAD",
        }
    )
    if anc_rc != 0:
        return _fail(
            f"rebase exited 0 but {remote}/{target} is still not an ancestor of "
            "HEAD — refusing to push work that isn't actually rebased.",
            steps,
        )

    # A push that reached the remote before the daemon stopped: the rebase dropped its
    # commits, so there is nothing to gate or push a second time.
    if params.get("_requeued"):
        rc, ahead = git(["rev-list", "--count", f"{remote}/{target}..HEAD"], root)
        if rc == 0 and ahead.strip() == "0":
            return _already_pushed(root, remote, target, branch, steps)

    # The affected-file set this push introduces, handed to the provision + gate
    # scripts so a repo can scope its work to what changed instead of gating every
    # project (issue #17). Computed here, post-rebase, so it is exactly this lane.
    affected = _affected_env(root, f"{remote}/{target}")

    # Provision and gate are the heavy part of a push: a full test suite. Only a few run at
    # once on the machine (``[push].max_gates``), and they run at a lower priority, so a
    # queue of pushes does not starve the sessions people work in (#75).
    from . import config  # local: actions.py stays importable headless

    niceness = config.push_gate_nice()
    with _gate_slot(ctx) as waited:
        if waited:
            steps.append(
                {"step": "gate-wait", "rc": 0, "out": "waited for a free gate slot", "s": waited}
            )
        # 3.5 Provision (optional, repo-owned). Runs AFTER the rebase and BEFORE the
        #    gate, so a fresh worktree has its environment (deps, venv, node_modules)
        #    before it is judged. A failure here is reported as PROVISIONING, not a gate
        #    failure — a missing `.venv`/`node_modules` is an env problem, not a broken
        #    change, and conflating them costs a whole push cycle chasing the wrong
        #    thing (issue #18). Should be idempotent; it re-runs on every push, which is
        #    also how a rebase that pulled in a new package is picked up.
        provision = os.path.join(root, PROVISION_PATH)
        if os.path.exists(provision):
            if not os.access(provision, os.X_OK):
                return _fail(
                    f"{PROVISION_PATH} exists but is not executable — refusing to push", steps
                )
            ctx.log(f"  running provision {PROVISION_PATH} (timeout {GATE_TIMEOUT}s)")
            t0 = time.monotonic()
            rc, out = run([provision], root, timeout=GATE_TIMEOUT, env=affected, nice=niceness)
            steps.append({"step": "provision", "rc": rc, "out": out[-4000:], "s": _since(t0)})
            if rc != 0:
                return _fail(
                    f"provisioning failed (rc={rc}) — not gating or pushing. This is an "
                    f"environment/setup failure in {PROVISION_PATH}, not your change:\n{out[-2000:]}",
                    steps,
                )

        # 4. Gate. Repo-owned. A gate that cannot run must FAIL, not skip: a gate
        #    that skips silently is worse than no gate, because it grants confidence
        #    nobody earned.
        gate = os.path.join(root, GATE_PATH)
        if os.path.exists(gate):
            if not os.access(gate, os.X_OK):
                return _fail(f"{GATE_PATH} exists but is not executable — refusing to push", steps)
            ctx.log(f"  running gate {GATE_PATH} (timeout {GATE_TIMEOUT}s)")
            t0 = time.monotonic()
            rc, out = run([gate], root, timeout=GATE_TIMEOUT, env=affected, nice=niceness)
            steps.append({"step": "gate", "rc": rc, "out": out[-8000:], "s": _since(t0)})
            if rc != 0:
                return _fail(_gate_failure_reason(rc, out), steps)
            gate_state = "passed"
        else:
            # Loud, and recorded in the result, so "no gate" can never look like
            # "gate passed" to anyone reading the queue.
            gate_state = "ABSENT"
            steps.append(
                {"step": "gate", "rc": 0, "out": f"no {GATE_PATH} in {root} — NOTHING VERIFIED"}
            )
            ctx.log(f"  ⚠ no gate at {GATE_PATH} — pushing unverified")

    # 5. Push.
    rc, sha = git(["rev-parse", "HEAD"], root)
    sha = sha.strip()
    if not ctx.allow_push:
        return {
            "ok": True,
            "pushed": False,
            "status": "dry_run",  # not "done": nothing reached the remote (issue #15)
            "reason": "dry run — everything up to push succeeded, but the daemon is "
            "NOT pushing (started without --allow-push). Nothing reached the remote. "
            "Enable with `cabildo service install --allow-push`.",
            "branch": branch,
            "gate": gate_state,
            "steps": steps,
        }
    # The daemon already ran the gate immediately above, so re-running the repo's
    # pre-push hook inside the push is redundant and, with a slow pre-push, times
    # the push out — nothing ever pushes (issue #14). Skip it by default; a repo can
    # keep it with [push].verify = true. The timeout is configurable for the same
    # reason: git's plain 120s guillotines a slow network / large push.
    push_timeout = int(config.push_timeout(cwd))
    push_cmd = ["push", remote, f"HEAD:{target}"]
    pre_push = _pre_push_state(root, verify=config.push_verify(cwd))
    if not config.push_verify(cwd):
        push_cmd.insert(1, "--no-verify")
    # When the repo keeps its pre-push hook ([push].verify = true), that hook may
    # be `cabildo githook pre-push` — which, seeing the agents that queued this
    # very push still live, would deny the daemon's own serialized push and
    # deadlock it. Mark this subprocess so the hook steps aside; the daemon IS the
    # serialization the hook exists to route people toward.
    t0 = time.monotonic()
    push_rc, push_out = run(
        ["git", *push_cmd], root, timeout=push_timeout, env={"CABILDO_GITHOOK_BYPASS": "1"}
    )
    steps.append({"step": "push", "rc": push_rc, "out": push_out[-4000:], "s": _since(t0)})
    if push_rc == 124:
        # A bare timeout reads like a network fault; name the usual cause instead.
        verify_note = (
            ""
            if not config.push_verify(cwd)
            else (
                " The repo's pre-push hook runs inside this push ([push].verify is on) "
                "and the daemon already ran gate.sh — set [push].verify = false to skip it."
            )
        )
        return _fail(
            f"git push exceeded {push_timeout}s (rc=124) — nothing pushed.{verify_note} "
            f"Raise [push].timeout_s if the push is merely slow, or check the push "
            f"transport (an SSH write that hangs while reads are fast is a network "
            f"black-hole, not a cabildo bug).",
            steps,
        )

    # 6. Verify against the REMOTE, not against push's exit code.
    #
    # An exit code is the command's opinion of itself. `git push | tail` reports
    # tail's success; `git add A B` with one bad path stages nothing and the
    # commit still "succeeds". This whole system exists because components report
    # success they never earned, so the one place it must not happen is here.
    # ls-remote asks the remote what it actually has.
    ver_rc, ver_out = git(["ls-remote", remote, f"refs/heads/{target}"], root)
    if ver_rc != 0:
        # "I could not check" is not "I did not do it". Claiming a failed push
        # here is unearned certainty in the other direction, and it points the
        # requester at exactly the wrong recovery (re-push, re-rebase).
        steps.append(
            {
                "step": "verify",
                "rc": ver_rc,
                "out": f"ls-remote failed — pushed state UNVERIFIED:\n{ver_out[-1000:]}",
            }
        )
        return {
            "ok": True,
            "pushed": None,
            "status": "unverified",  # not "done": the remote could not be checked
            "reason": f"push reported rc={push_rc} but the remote could not be "
            "reached to verify — the push is UNVERIFIED, not failed. Check the "
            "remote yourself before retrying anything.",
            "branch": branch,
            "head": sha[:12],
            "target": f"{remote}/{target}",
            "gate": gate_state,
            "steps": steps,
        }
    remote_sha = ver_out.split()[0] if ver_out.split() else ""
    pushed = remote_sha == sha
    detail = "tip MATCH"
    if not pushed and remote_sha:
        # The tip moved — another push may have pushed on top between ours and
        # this look. Tip equality answers "am I the newest commit?", which is
        # not the question. The question is "is my work on the branch?" —
        # answer it by ancestry against the tip the remote just reported.
        f_rc, _ = git(["fetch", remote, target], root)
        if f_rc == 0 and git(["merge-base", "--is-ancestor", sha, remote_sha], root)[0] == 0:
            pushed = True
            detail = f"tip moved to {remote_sha[:12]}, our commit is an ancestor"
    steps.append(
        {
            "step": "verify",
            "rc": 0 if pushed else 1,
            "out": f"{remote}/{target} is at {remote_sha[:12] or '?'}; "
            f"we pushed {sha[:12]}; {detail if pushed else 'MISMATCH'}",
        }
    )
    if not pushed:
        return _fail(
            f"push reported rc={push_rc} but {remote}/{target} is at "
            f"{remote_sha[:12] or '<unknown>'} and does not contain {sha[:12]} — "
            f"I did NOT push this. Do not trust the push output:\n{push_out[-1500:]}",
            steps,
        )

    # 7. Sync the pusher's LOCAL target branch to the just-pushed remote tip.
    #    The push advanced origin/target; local `target` (a lane push never has it
    #    checked out) would otherwise drift one commit further behind on every
    #    push (issue #20). Non-destructive by default and NEVER fails the push: a
    #    push that reached the remote has already succeeded, and a checkout we
    #    can't fast-forward is a warning, not a failure.
    local_sync = _local_sync(
        origin_root, remote, target, branch, sha, config.push_local_sync(cwd), steps, ctx
    )

    # 8. Remove the throwaway worktree now that its work is on the remote, so
    #    worktrees do not accumulate (issue #24). Opt-in and strictly guarded;
    #    never fails the push (it already succeeded).
    worktree_cleanup = _remove_merged_worktree(
        origin_root, branch, remote, target, config.push_cleanup_lanes(cwd), steps, ctx
    )

    return {
        "ok": True,
        "pushed": True,
        "branch": branch,
        "head": sha[:12],
        "sha": sha,
        "remote_url": git(["remote", "get-url", remote], root)[1],
        "target": f"{remote}/{target}",
        "gate": gate_state,
        "pre_push": pre_push,
        "verified": f"{remote}/{target} contains {sha[:12]} per ls-remote ({detail})",
        "local_sync": local_sync.summary,
        "local_behind": local_sync.behind,
        "isolated": isolated,
        "note": (
            f"your checkout {origin_root} was not touched. Its branch still holds your commits "
            f"under the ids they had before the rebase: update it with "
            f"{_UPDATE_AFTER_ISOLATION} when you can."
            if isolated
            else None
        ),
        "worktree_cleanup": worktree_cleanup,
        "steps": steps,
    }


def _already_pushed(
    root: str, remote: str, target: str, branch: str, steps: list[dict[str, Any]]
) -> dict[str, Any]:
    """The result of a queued-again push whose commits are already on the remote."""
    sha = git(["rev-parse", "HEAD"], root)[1].strip()
    return {
        "ok": True,
        "pushed": True,
        "branch": branch,
        "head": sha[:12],
        "sha": sha,
        "remote_url": git(["remote", "get-url", remote], root)[1],
        "target": f"{remote}/{target}",
        "gate": "not run again",
        "reason": "already on the remote: it was pushed before the daemon restarted",
        "steps": steps,
    }


_FETCH_PAUSES = (5.0, 15.0, 30.0)  # seconds before each further try
_NETWORK_ERRORS = (
    "could not resolve",
    "temporary failure in name resolution",
    "name or service not known",
    "connection timed out",
    "connection refused",
    "connection reset",
    "connection closed by",
    "network is unreachable",
    "no route to host",
    "operation timed out",
)


def _network_failure(output: str) -> bool:
    """Whether git's output says the remote could not be reached."""
    return any(error in output.lower() for error in _NETWORK_ERRORS)


def _fetch(git: Any, remote: str, target: str, root: str) -> tuple[int, str]:
    """``git fetch``, tried again after a pause while the network is the reason it fails."""
    rc, out = git(["fetch", remote, target], root)
    for pause in _FETCH_PAUSES:
        if rc == 0 or not _network_failure(out):
            break
        time.sleep(pause)
        rc, out = git(["fetch", remote, target], root)
    return rc, out


def _push_rate_refusal(session: Any, target: str, cwd: str) -> str | None:
    """A reason to refuse when ``session`` already landed too many pushes on ``target`` lately.

    Every push of a runaway loop is valid by itself, so only the count shows it (#39). Counts
    the session's finished pushes in ``intents``; a request with no session is never limited.
    """
    from . import config, store  # local: actions.py stays importable headless

    limit, window = config.push_rate(cwd)
    if not limit or not isinstance(session, str) or not session:
        return None
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT params FROM intents WHERE action='push' AND status='done' "
            "AND from_session=? AND finished_at>=?",
            (session, time.time() - window),
        ).fetchall()
    landed = 0
    for row in rows:
        try:
            if json.loads(row["params"]).get("target", "main") == target:
                landed += 1
        except ValueError:
            continue
    if landed < limit:
        return None
    return (
        f"rate limit: this session already landed {landed} pushes on {target} in the last "
        f"{window / 60:g} minutes (limit {limit}). A loop that pushes on every pass looks like "
        "this. Batch your commits and push once, or raise [push].max_per_window in "
        ".cabildo/config.toml."
    )


def _isolated_checkout(root: str, sha: str) -> tuple[str | None, str]:
    """A checkout the daemon owns, detached at ``sha``, as ``(path, error)``.

    It is a worktree of ``root`` kept between pushes, so its ignored files (a venv,
    node_modules) stay warm. Resetting it is safe: nobody else works there. Untracked files are
    cleaned but ignored ones are not.
    """
    import hashlib

    from . import store

    key = hashlib.sha1(root.encode(), usedforsecurity=False).hexdigest()[:12]
    path = store.home() / "gate-worktrees" / f"{Path(root).name}-{key}"
    path.parent.mkdir(parents=True, exist_ok=True)
    if (path / ".git").exists():
        rc, out = git(["checkout", "--detach", "--force", sha], str(path))
        if rc == 0:
            rc, out = git(["clean", "-fd"], str(path))
        if rc == 0:
            return str(path), ""
        git(["worktree", "remove", "--force", str(path)], root)
        shutil.rmtree(path, ignore_errors=True)
    git(["worktree", "prune"], root)
    rc, out = git(["worktree", "add", "--detach", "--force", str(path), sha], root)
    return (str(path), "") if rc == 0 else (None, out)


def _pre_push_state(root: str, *, verify: bool) -> str:
    """What happened to the repo's pre-push hook: ``ran``, ``skipped`` (a hook exists but the
    push used ``--no-verify``) or ``none`` (the repo has no such hook). The gate passing says
    nothing about a hook that holds checks the gate does not (#32).
    """
    if verify:
        return "ran"
    rc, out = git(["rev-parse", "--git-path", "hooks/pre-push"], root)
    if rc != 0:
        return "none"
    hook = Path(out.strip())
    hook = hook if hook.is_absolute() else Path(root) / hook
    return "skipped" if hook.is_file() else "none"


@dataclass(frozen=True)
class LocalSync:
    """The ``local-sync`` outcome of a push.

    ``behind`` is True when the pusher is on the target branch and that branch does not
    contain the pushed commit, so the pusher has to update it.
    """

    summary: str
    behind: bool = False


def _local_sync(
    root: str,
    remote: str,
    target: str,
    branch: str,
    sha: str,
    mode: str,
    steps: list[dict[str, Any]],
    ctx: Ctx,
) -> LocalSync:
    """Update local ``target`` to the just-pushed ``remote/target`` per ``mode``
    ("off" | "ff-only" | "reset") and append a ``local-sync`` step. Never raises and
    never fails the push (issue #20).

    ``ff-only`` fast-forwards ``target`` and refuses (warns) on divergence or
    when ``target`` is checked out in a worktree; ``reset`` force-updates it;
    ``off`` does nothing. When ``target`` is this checkout's own branch nothing is
    changed: it holds the pushed ``sha`` unless the push ran in the daemon's own
    checkout and rebased there.
    """

    def record(rc: int, out: str, summary: str, *, behind: bool = False) -> LocalSync:
        steps.append({"step": "local-sync", "rc": rc, "out": out[-2000:]})
        ctx.log(f"  local-sync ({mode}): {summary}")
        return LocalSync(summary, behind)

    if branch == target:
        if git(["merge-base", "--is-ancestor", sha, "HEAD"], root)[0] == 0:
            return record(
                0, f"pushed from {target} itself", f"local {target} already at the pushed commit"
            )
        return record(
            0,
            f"pushed from {target}; HEAD of {root} does not contain {sha[:12]}",
            f"local {target} NOT synced: it still holds your commits under the ids they had "
            f"before the rebase. Update it with {_UPDATE_AFTER_ISOLATION}.",
            behind=True,
        )

    if mode == "off":
        return record(0, "local_sync = off", "off — local branch untouched")

    if mode == "reset":
        # Force-update the local target ref to the remote tip. `fetch` still
        # refuses when target is checked out in a worktree; we warn, never touch
        # a tree we did not create.
        rc, out = git(["fetch", remote, f"+{target}:{target}"], root)
        if rc == 0:
            return record(0, out, f"local {target} hard-synced to {remote}/{target}")
        return record(
            0,  # a refusal is not a push failure
            out,
            f"local {target} NOT synced (reset refused) — likely checked out in a "
            f"worktree; sync it there by hand:\n{out[-400:]}",
        )

    # ff-only (the default): a plain fetch into the branch is a fast-forward or
    # nothing; it refuses a non-ff and a checked-out target, which is exactly the
    # safe behavior — advance when clean, warn otherwise.
    rc, out = git(["fetch", remote, f"{target}:{target}"], root)
    if rc == 0:
        return record(0, out, f"local {target} fast-forwarded to {remote}/{target}")
    return record(
        0,  # never fail the push on a sync refusal
        out,
        f"local {target} diverged or is checked out — NOT synced (no work lost). "
        f"Fast-forward it yourself when clean:\n{out[-400:]}",
    )


def _fail(reason: str, steps: list[dict[str, Any]]) -> dict[str, Any]:
    return {"ok": False, "pushed": False, "reason": reason, "steps": steps}


# moon prints an upgrade banner into gate output; it is noise that, because the
# inbox previews the DM, truncates the one line an agent needs — which task
# failed and why (issue #22).
_BANNER_RE = re.compile(
    r"(^\s*▮)|(There's a new version of moon)|(moonrepo\.dev/blog)|"
    r"(Run proto install moon)|(OpenTelemetry, shared worktree cache)",
)
# Lines that name the actual failure, to lead the DM with.
_FAILURE_RE = re.compile(
    r"(?i)(^\s*[×✘]\s)|(\bFAILED?\b)|(\bERR_[A-Z_]+)|(error TS\d+)|"
    r"(\bnot found\b)|(Error:)|(\bexit code\b)|(Task .* failed)",
)


def _clean_gate_output(out: str) -> str:
    """Drop the moon upgrade banner from gate output so it cannot crowd out or
    truncate the real error (issue #22).
    """
    return "\n".join(ln for ln in out.splitlines() if not _BANNER_RE.search(ln))


def _gate_failure_reason(rc: int, out: str) -> str:
    """Compose the push-failure reason so the failing task leads, the moon banner
    is gone, and the full (cleaned) tail still rides along for `get_message`.
    """
    cleaned = _clean_gate_output(out)
    lead = [ln.strip() for ln in cleaned.splitlines() if _FAILURE_RE.search(ln)]
    # De-dup, keep order, cap so the preview stays about the failure.
    seen: set[str] = set()
    lead = [x for x in lead if x and not (x in seen or seen.add(x))][:4]
    head = f"gate failed (rc={rc}) — not pushing."
    if lead:
        head += "\n" + "\n".join(lead)
    return f"{head}\n\n{cleaned[-2000:]}"


def _remove_merged_worktree(
    root: str,
    branch: str,
    remote: str,
    target: str,
    mode: str,
    steps: list[dict[str, Any]],
    ctx: Ctx,
) -> dict[str, Any]:
    """After a verified-successful push, remove the throwaway worktree so they
    stop accumulating (issue #24). Conservative by construction: only a LINKED
    worktree with no uncommitted tracked changes whose HEAD is already merged into
    ``<remote>/<target>`` (nothing to lose), and only when
    ``[push].cleanup_lanes = "merged"``. Never a main checkout, never a worktree
    with unpushed work. Removal runs from the main repo; the merged branch is then
    deleted with ``git branch -d`` (which refuses if somehow not merged).
    """

    def record(removed: bool, reason: str, detail: str) -> dict[str, Any]:
        steps.append({"step": "worktree_cleanup", "rc": 0, "out": f"{reason}: {detail}"})
        return {"removed": removed, "reason": reason, "detail": detail}

    if mode != "merged":
        return record(False, "off", "cleanup disabled ([push].cleanup_lanes)")
    # A main checkout has a `.git` directory; a linked worktree has a `.git` file.
    if not os.path.isfile(os.path.join(root, ".git")):
        return record(False, "not-a-worktree", "root is a main checkout, not a linked worktree")
    # Never discard uncommitted tracked work (untracked build dirs are fine to drop).
    rc, out = git(["status", "--porcelain", "--untracked-files=no"], root)
    if rc != 0 or out.strip():
        return record(False, "dirty", "worktree has uncommitted tracked changes; keeping it")
    # Only when HEAD is fully merged into the remote target — otherwise there is
    # unpushed work and removing the worktree would lose it.
    anc_rc, _ = git(["merge-base", "--is-ancestor", "HEAD", f"{remote}/{target}"], root)
    if anc_rc != 0:
        return record(False, "not-merged", f"HEAD is not yet in {remote}/{target}; keeping it")
    rc, common = git(["rev-parse", "--path-format=absolute", "--git-common-dir"], root)
    main_root = os.path.dirname(common.strip()) if rc == 0 and common.strip() else ""
    if not main_root or not os.path.isdir(main_root):
        return record(False, "no-main", "could not locate the main repo to remove from")
    rc, out = git(["worktree", "remove", "--force", root], main_root)
    if rc != 0:
        return record(False, "remove-failed", out[-400:])
    git(["worktree", "prune"], main_root)
    git(["branch", "-d", branch], main_root)  # safe: -d refuses an unmerged branch
    ctx.log(f"  removed merged worktree {root} ({branch})")
    return record(True, "removed", f"removed merged worktree {root} and branch {branch}")


# --------------------------------------------------------------------------- #
# spawn
# --------------------------------------------------------------------------- #
# Every role shares this. The rules are stated as mechanism, not encouragement:
# each one exists because it was violated in a shared tree on 2026-07-15.
_COMMON = """
You are one agent in a fleet coordinated over the cabildo bus.

Your tree is yours. You are running in a dedicated git worktree on your own
branch. Nobody else edits these files. Work here freely; never `cd` to another
worktree or the main checkout to "just fix one thing".

{flow}

Talk on the bus: `send` to report or ask, `inbox` to read (messages are never
auto-read), `read` to mark. Use `urgent=True` ONLY when you are blocked and
someone must act — it prevents the recipient from ending their turn. Message
@jorge (the human) for a decision only he can make; it pops a notification on
his desktop, so make it worth interrupting him for.

Be brief on #general. A post there is read by every agent, so it costs several
times what it looks like. Detail goes in a DM to whoever needs it.

You were spawned by {parent}, and {parent} is owed your outcome. When the task
is done — committed and handed off per the flow above, or blocked for good — DM
{parent} a short report: what you did, where it stands, what they must know. Do not end your
final turn without sending it; a worker that vanishes silently costs more than
one that never started.

You may spawn helper agents for genuinely parallel subtasks:
`request(action="spawn", params={{"role": "qa", "task": "...", "repo": "..."}})`.
The daemon enforces the fleet cap, the usage budget, and a depth limit — its
refusal is an answer, not an obstacle to route around.

The win condition is shared: the gate passes on {target}. Not your own
scoreboard. You do not get to declare your own work done — the gate does.
"""

ROLES: dict[str, str] = {
    "pm": _COMMON
    + """
YOUR ROLE: PM / coordinator (@pm).
You own the work queue and sequencing: what is next, what is blocked, what is
duplicated. You do not write feature code.
Your value is preventing two agents from doing the same work or colliding on the
same scope — check `list_agents` and `claims` before assigning.
Beware your own failure mode: a PM that generates work to look busy is worse
than no PM. If nothing needs coordinating, say so and stop.
""",
    "qa": _COMMON
    + """
YOUR ROLE: QA / testing (@qa).
You own whether the gate can be TRUSTED, not the bug count. A gate that silently
skips is worse than no gate: it grants confidence nobody earned. Hunt for gates
that pass without verifying — a missing sibling repo, a skipped suite, an
unrunnable script — and make them fail loudly instead.
Your win condition is "the gate is trustworthy and green", never "bugs found".
Do not optimise for finding things; a QA agent rewarded for bugs will always
find bugs, and that is a local optimum that costs the team.
""",
    "ux": _COMMON
    + """
YOUR ROLE: UI / UX (@ux).
You own the interface and its visual verification.
Verify by driving the real thing, not by reasoning about it. Prefer bundling and
loading over file:// to standing up a server — a backgrounded dev server inside
a subshell is orphaned at birth and leaks forever. If you must run one, own its
teardown; two such servers ran for over two days on this machine.
Never reap a port you did not start: it is probably a shared stack someone else
is driving right now.
""",
}


# The git flow the spawn prompt describes is chosen per repo from [push].mode, so
# an agent is never told to do the one thing the daemon will refuse. Two words,
# two directions, never overloaded: `push` moves committed work to origin/{target}
# (the write path); "catch up" moves origin/{target} down into the local {target}
# (the read-back path, done for you after a push). "manual" repos are offered
# neither — cabildo does not push for them at all.
_FLOW_PUSH = """\
You do not push, and cabildo never pushes for you unless you ask it to push. When
your work is committed and you want it on origin/{target}, call
`request(action="push", params={{"cwd": "{worktree}"}})`. A single-threaded daemon
serialises fetch/rebase/gate/push, so your push cannot race anyone's, and it DMs
you the result. `push` moves your committed work to origin/{target}; it does NOT
touch your local {target}. Keeping local {target} current is the opposite
direction ("catch up"), and cabildo catches it up for you after a successful push,
so you never reach for `git reset --hard`. Pushing requires a CLEAN tree — commit
first; the daemon will not decide what to commit for you. If a push fails, the
failure is yours to fix, not to retry blindly.\
"""

_FLOW_MANUAL = """\
This project pushes by hand. cabildo does NOT push or push for it — that path is
turned off for this repo — so do not queue a push and do not run `git push` on
your own. Commit your work in this worktree and DM your spawner when it is ready;
a human decides when and how it reaches origin/{target}.\
"""

_FLOW = {"auto": _FLOW_PUSH, "manual": _FLOW_MANUAL}


# Model aliases the spawner accepts. Not every string claude accepts: a spawn
# spec is config, and config that passes through unvalidated becomes an
# injection point on a command line.
MODELS = {"haiku", "sonnet", "opus"}


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9-]+", "-", s.lower()).strip("-")[:40]


def _reconcile_live(conn) -> int:
    """Count live spawned agents from the ledger, marking dead ones as such.

    The ledger and not daemon memory, because daemon memory dies with the
    daemon: a restart would reset the fleet cap to zero while yesterday's
    agents are still burning tokens. A status row is a claim; the PID check is
    the audit.
    """
    from . import store

    live = 0
    for r in store.live_spawns(conn):
        pid = r["pid"]
        if pid:
            try:
                os.kill(pid, 0)
                live += 1
                continue
            except ProcessLookupError:
                pass
            except PermissionError:
                # The PID exists but is not ours — somebody is home. PID reuse
                # can make this a stranger; counting a stranger against the cap
                # errs on the side of spawning less, which is the safe side.
                live += 1
                continue
        store.mark_spawn_dead(conn, r["tag"])
    return live


def _throttle(ctx: Ctx) -> dict[str, Any] | None:
    """Refuse to spawn when the trailing burn is already over budget. The
    spawner is the only place new load originates, so it is the only place a
    throttle actually bites.
    """
    if not ctx.budget:
        return None
    from . import usage  # local: keeps the transcript scan off the import path

    s = usage.summarize(time.time() - ctx.budget_days * 86400)
    spent = s["totals"].get("weighted", 0.0)
    f = usage.forecast(spent, ctx.budget, usage.rate_per_hour(s["by_hour"]))
    if f["state"] in ("OVER", "CRITICAL"):
        return {
            "ok": False,
            "reason": f"throttled: {f['pct']:.1f}% of a {ctx.budget:,.0f} weighted-token "
            f"budget over {ctx.budget_days:g}d ({f['state']}). "
            + (
                f"At the current rate you cross it in {f['hours_left']:.1f}h (~{f['eta']}). "
                if f["hours_left"]
                else ""
            )
            + "Spawning more agents now would burn the rest faster. Not spawning.",
            "usage": f,
        }
    return None


def spawn(params: dict[str, Any], ctx: Ctx) -> dict[str, Any]:
    """Create an isolated worktree and launch a headless agent in it.

    Isolation is not advice here. The only way to get an agent is to get one in
    its own tree, so there is nothing to remember and nothing to defect from.
    """
    from . import config, creation_store, start_command, store  # local: importable headless
    from .context import git_project

    role = params.get("role")
    task = params.get("task")
    repo = params.get("repo")
    target = params.get("target", "main")
    model = params.get("model")
    # Stamped by the MCP server / CLI from the resolved identity, never claimed
    # by the caller. Whoever asked is the parent; the child reports back to it.
    parent = params.get("_from_session") or store.HUMAN_SESSION
    if role not in ROLES:
        raise Reject(f"unknown role {role!r}; allowed: {sorted(ROLES)}")
    if not isinstance(task, str) or len(task.strip()) < 10:
        raise Reject("params.task must be a real instruction (>=10 chars)")
    if not isinstance(repo, str) or not os.path.isdir(repo):
        raise Reject(f"params.repo is not a directory: {repo!r}")
    if not target.replace("-", "").replace("_", "").replace("/", "").isalnum():
        raise Reject(f"params.target must be a plain ref name, got {target!r}")
    if model is not None and model not in MODELS:
        raise Reject(f"unknown model {model!r}; allowed: {sorted(MODELS)}, or omit for the default")

    conn = store.connect()
    try:
        # Lineage first: depth comes from the ledger, and the guard sits at the
        # single choke point every spawn must pass. There is no second door.
        depth = creation_store.depth(conn, parent) + 1
        if depth > ctx.max_depth:
            return {
                "ok": False,
                "reason": f"spawn depth {depth} exceeds the limit ({ctx.max_depth}). "
                "You are too deep in the tree to delegate further — do the "
                "work yourself, or DM your spawner to ask for help.",
            }

        live = _reconcile_live(conn)
        if live >= ctx.max_agents:
            return {
                "ok": False,
                "reason": f"at the {ctx.max_agents}-agent cap; {live} still running. Not spawning.",
            }

        throttled = _throttle(ctx)
        if throttled:
            ctx.log(f"  ⛔ {throttled['reason'][:90]}")
            return throttled

        claude = shutil.which("claude")
        if not claude:
            raise Reject("no `claude` on PATH — cannot spawn")

        rc, root = git(["rev-parse", "--show-toplevel"], repo)
        if rc != 0:
            raise Reject(f"not a git repository: {repo}")
        root = root.strip()
        by_agent = parent != store.HUMAN_SESSION
        if by_agent and (why := config.authority_refusal(role, root, git_project(root)[1])):
            raise Reject(why)

        stamp = time.strftime("%m%d-%H%M%S")
        branch = f"agent/{role}/{stamp}"
        wt = os.path.join(os.path.dirname(root), WORKTREE_DIRNAME, f"{_slug(role)}-{stamp}")
        os.makedirs(os.path.dirname(wt), exist_ok=True)

        rc, out = git(["fetch", "origin", target], root)
        base_ref = f"origin/{target}" if rc == 0 else target
        rc, out = git(["worktree", "add", "-b", branch, wt, base_ref], root)
        if rc != 0:
            return {"ok": False, "reason": f"could not create worktree: {out[:800]}"}

        if not ctx.allow_spawn:
            git(["worktree", "remove", "--force", wt], root)
            git(["branch", "-D", branch], root)
            return {
                "ok": True,
                "spawned": False,
                "reason": "dry run — worktree created and removed cleanly; would have "
                f"launched {role} in {wt}. Start the daemon with --allow-spawn to "
                "actually launch agents.",
                "would_run": f"claude -p <task> (role={role}, "
                f"model={model or 'default'}, depth={depth}, cwd={wt})",
            }

        parent_label = store.display_name(store.get_session(conn, parent), parent)
        # The git-flow paragraph is chosen from this repo's push.mode: a "manual"
        # repo is never told to push (the daemon would refuse it anyway), a "push"
        # repo gets the push + catch-up instructions.
        flow = _FLOW["manual" if config.push_mode(root) == "manual" else "auto"]
        prompt = (
            ROLES[role]
            .replace("{flow}", flow)
            .format(target=target, worktree=wt, parent=parent_label)
        )
        log_path = os.path.join(wt, f".agent-{role}.log")
        cmd = start_command.command(
            [claude, "-p", task, "--append-system-prompt", prompt, "--add-dir", root],
            # a headless agent cannot answer a prompt, and it is there to edit files
            default_mode="acceptEdits",
            role_mode=config.role_permission_mode(role, root, git_project(root)[1]),
            cwd=root,
        )
        if model:
            cmd += ["--model", model]
        # The agent's identity, decided here rather than inferred later. Both its
        # SessionStart hook and its MCP server inherit this from the same process,
        # so they cannot disagree about who it is.
        tag = f"spawn-{role}-{stamp}-{os.getpid()}"
        # Ledger row goes in BEFORE the process starts: the child's SessionStart
        # backfills it by tag, and a row that arrives after the child registers
        # would lose that race.
        store.record_spawn(
            conn,
            tag=tag,
            parent_session=parent,
            role=role,
            task=task,
            model=model,
            depth=depth,
            worktree=wt,
            branch=branch,
            log=log_path,
        )
        child = str(uuid.uuid4())
        cmd += ["--session-id", child]
        creation_store.create(conn, parent, child, keep=True, max_depth=ctx.max_depth)
        logf = open(log_path, "wb")
        proc = subprocess.Popen(
            cmd,
            cwd=wt,
            stdout=logf,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,  # survives the daemon; it is not our child to babysit
            env=_child_env(wt, tag, role),
        )
        store.set_spawn_pid(conn, tag, proc.pid)
        ctx.log(
            f"  🚀 launched {role} pid={proc.pid} (depth {depth}, "
            f"for {parent_label}) — verifying it's really alive…"
        )

        alive, sid, why = _verify_spawn(proc, wt, ctx, tag=tag)
        base = {
            "role": role,
            "pid": proc.pid,
            "worktree": wt,
            "branch": branch,
            "log": log_path,
            "parent": parent_label,
            "depth": depth,
            "model": model or "default",
        }
        if not alive:
            # Popen succeeding means the OS forked, nothing more. The first spawn
            # this daemon ever did "succeeded" while the agent sat there mute and
            # exited: every mcp call denied, no permission prompt possible. Reporting
            # that as success is the exact failure this system exists to catch.
            store.mark_spawn_dead(conn, tag)
            creation_store.forget(conn, child)
            return {
                **base,
                "ok": False,
                "spawned": False,
                "reason": f"launched but did not survive: {why}. Last words:\n"
                f"{_tail(log_path, 900)}",
            }
        return {
            **base,
            "ok": True,
            "spawned": True,
            "session": sid,
            "verified": f"registered on the bus as {(sid or '?')[:8]}"
            if sid
            else "process alive, but it has NOT registered on the bus",
            "reason": f"{role} is running in its own worktree on {branch}, "
            f"reporting to {parent_label}."
            + (
                ""
                if sid
                else " NOTE: it has not announced itself on the "
                "bus — it may lack permission to use the bus tools, in "
                "which case it can work but cannot talk."
            ),
        }
    finally:
        conn.close()


def _child_env(wt: str, tag: str, role: str) -> dict[str, str]:
    """The environment of a spawned agent. Its SessionStart hook gives it ``role`` (ROLES-14)."""
    env = {**os.environ, "CLAUDE_PROJECT_DIR": wt, "CABILDO_TAG": tag, "CABILDO_ROLE": role}
    env.pop("CABILDO_PARENT", None)  # the creation tree says who created it
    return env


def _tail(path: str, n: int) -> str:
    try:
        with open(path, "rb") as f:
            return f.read()[-n:].decode(errors="replace").strip() or "(empty)"
    except OSError:
        return "(no log)"


def _verify_spawn(
    proc, wt: str, ctx: Ctx, *, tag: str, timeout: int = 25
) -> tuple[bool, str | None, str]:
    """Did it actually start, and did it reach the bus as the agent we launched?

    Two independent checks, because they fail differently: the process being
    alive says the binary ran; a row carrying OUR tag says its SessionStart hook
    fired and bound the identity we handed it. Matching on cwd instead would
    happily find a leftover row from a previous agent in a reused worktree and
    report someone else's success as ours.
    """
    from . import store

    conn = store.connect()
    deadline = time.time() + timeout
    try:
        while time.time() < deadline:
            if proc.poll() is not None:
                return False, None, f"exited rc={proc.returncode} within {timeout}s"
            sid = store.session_for_tag(conn, tag)
            if sid:
                return True, sid, "registered"
            time.sleep(1)
        return True, None, "alive but never registered on the bus"
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# ask
# --------------------------------------------------------------------------- #
def ask(params: dict[str, Any], ctx: Ctx) -> dict[str, Any]:
    """Put a question to the human as a desktop notification with buttons, and
    post his answer back to the asker as a DM from @jorge.

    Returns as soon as the notification is up. The human may take ten minutes;
    the queue is single-threaded and must keep draining, so the wait happens on
    a thread and the answer arrives on the bus, asynchronously, like everything
    else here.
    """
    from . import desktop, store  # local: actions.py stays importable headless

    question = params.get("question")
    options = params.get("options") or ["yes", "no"]
    context = params.get("context") or ""
    asker = params.get("_from_session")
    asker_name = params.get("_from_handle") or "an agent"
    project = params.get("_project") or ""

    if not isinstance(question, str) or len(question.strip()) < 5:
        raise Reject("params.question must be a real question (>=5 chars)")
    if not isinstance(options, list) or not (1 <= len(options) <= 4):
        raise Reject("params.options must be a list of 1-4 short strings")
    options = [str(o)[:24] for o in options]
    if not desktop.available():
        return {
            "ok": False,
            "reason": "no desktop notifications available here "
            "(no session bus / no notify-send) — ask on the bus instead",
        }

    # Everything the human needs to answer without hunting for a terminal.
    where = os.path.basename(project.rstrip("/")) if project else "?"
    summary = f"❓ {asker_name} needs your call — {where}"
    body = question if not context else f"{question}\n\n{context}"

    up = threading.Event()

    def wait_and_post() -> None:
        # ask() blocks until clicked, so "did it appear?" can only be answered
        # from in here. Claiming the popup is up before it is would be the same
        # unearned success this action exists to route around.
        up.set()
        choice = desktop.ask(summary, body, options)
        conn = store.connect()
        try:
            if choice is None:
                store.post_message(
                    conn,
                    from_session=store.HUMAN_SESSION,
                    from_handle=store.HUMAN_HANDLE,
                    body=f"(no answer — the notification for {question!r} was dismissed. "
                    "Ask again on the bus if you're still blocked.)",
                    to_session=asker,
                    project=project or None,
                    urgent=False,
                )
            else:
                store.post_message(
                    conn,
                    from_session=store.HUMAN_SESSION,
                    from_handle=store.HUMAN_HANDLE,
                    body=f"{choice}\n\n(in answer to: {question})",
                    to_session=asker,
                    project=project or None,
                    # Urgent so the asker cannot idle through the answer it asked for.
                    urgent=True,
                )
            ctx.log(f"  💬 jorge answered {choice!r} to {asker_name}")
        finally:
            conn.close()

    t = threading.Thread(target=wait_and_post, daemon=True)
    t.start()
    if not up.wait(timeout=5):
        return {
            "ok": False,
            "asked": False,
            "reason": "could not get the question in front of him — the "
            "notifier thread never started. Ask on the bus instead.",
        }
    return {
        "ok": True,
        "asked": True,
        "question": question,
        "options": options,
        "reason": "the question is in front of him; his answer will arrive as an "
        "urgent DM from @jorge whenever he clicks. Do not block on it — "
        "go do something else and read your inbox. If he dismisses it "
        "you get told that too, rather than silence.",
    }


def _wait_for_pairing(svc: Any, timeout: float = 20.0) -> list[Any]:
    """Machines announcing a pairing, waiting up to ``timeout`` for the first, then
    3 s more in case a second one shows up.
    """
    if svc.mdns is None:
        return []
    end = time.time() + timeout
    while time.time() < end:
        if svc.mdns.pairing_peers():
            time.sleep(3.0)
            break
        time.sleep(0.5)
    return svc.mdns.pairing_peers()


def pair(params: dict[str, Any], ctx: Ctx) -> dict[str, Any]:
    """Pair this machine with another one on the LAN (see pair.py).

    Without ``pin``: open a 10 minute pairing window and return the PIN to show the
    user. With ``pin``: join the machine that is announcing a pairing, or the one
    at ``host`` + ``port`` when given.
    """
    from . import lan, mdns
    from . import pair as lanpair  # local: actions.py stays importable headless

    svc = lan.SERVICE
    if svc is None:
        return {
            "ok": False,
            "reason": "the LAN service is not running in this daemon: it needs openssl, "
            "[lan] enabled not set to false, a free [lan] port, and a daemon not "
            "started with --once. Check the daemon log.",
        }
    pin = str(params.get("pin") or "").strip()
    if not pin:
        w = svc.open_pairing()
        where = " or ".join(f"{a}:{svc.port}" for a in mdns.local_addresses())
        return {
            "ok": True,
            "pin": w.pin,
            "reason": f"PIN {w.pin} (valid 10 minutes, 5 tries). On the other machine: "
            f'MCP request("pair", {{"pin": "{w.pin}"}}). '
            f'If it finds nothing, add "host" and "port" to params: {where}',
        }
    if not re.fullmatch(r"\d{6}", pin):
        raise Reject("params.pin must be the 6 digits shown on the other machine")
    host = params.get("host")
    if host:
        port = int(params.get("port") or 0)
        if port <= 0:
            raise Reject('params.port is required with "host" (shown on the other machine)')
        hosts = [str(host)]
    else:
        heard = _wait_for_pairing(svc)
        if not heard:
            return {
                "ok": False,
                "reason": "no machine is announcing a pairing on this network (mDNS may "
                'be blocked). Retry with "host" and "port" from the other machine.',
            }
        if len(heard) > 1:
            found = ", ".join(f"{s.hosts[0]}:{s.port}" for s in heard)
            return {
                "ok": False,
                "reason": f"more than one machine is pairing ({found}). Retry with "
                '"host" and "port".',
            }
        hosts, port = list(heard[0].hosts), heard[0].port
    peer = None
    for h in hosts:
        try:
            peer = lanpair.join(svc.me, h, port, pin, svc.port)
            break
        except lanpair.Unreachable:
            continue  # the other machine has several addresses; try the next
        except lanpair.PairError as e:
            return {"ok": False, "reason": f"pairing failed: {e}"}
    if peer is None:
        return {"ok": False, "reason": f"cannot reach {', '.join(hosts)} on port {port}."}
    svc.wake.set()
    return {
        "ok": True,
        "peer": peer.node,
        "reason": f"paired with {peer.label} ({peer.host}:{peer.port}). {_what_is_shared()}",
    }


def _what_is_shared() -> str:
    from . import config, store  # local: actions.py stays importable headless

    """What the two laptops send each other right after a pairing, in one sentence each.

    #general is shared when ``[chat] share_general`` is on or its channel row says ``shared``.
    """
    conn = store.connect()
    try:
        room = store.channel(conn, store.DEFAULT_TOPIC)
    finally:
        conn.close()
    general = (
        "#general is shared: every post reaches the other laptop."
        if config.share_general() or (room is not None and room.scope == "shared")
        else "#general stays on each laptop."
    )
    return (
        f"{general} A room joined with scope=shared reaches it. A project channel (#proj:x) "
        "reaches it when it has an agent of that project. `cabildo machines` lists what "
        "each laptop receives."
    )


# --------------------------------------------------------------------------- #
# Wake
# --------------------------------------------------------------------------- #
_WAKE_PROMPT = (
    "You have a message waiting from {sender}. Call inbox (message_id={message_id}) to read it."
)


class _WakeStore:
    """The ``musil.machine.Store`` of one wake. ``resume`` starts the session."""

    def __init__(
        self, conn: sqlite3.Connection, session_id: str, resume: Callable[[], None]
    ) -> None:
        self.conn = conn
        self.session_id = session_id
        self.resume = resume

    def load(self) -> Wake:
        from . import lifetime_store, procs
        from .wake_model import Wake

        # The wakes that ran to their end: the one running now is not among them.
        (used,) = self.conn.execute(
            "SELECT count(*) FROM intents WHERE action='wake' AND status='done'"
            " AND created_at > ? AND json_extract(params, '$.session_id') = ?",
            (time.time() - 3600, self.session_id),
        ).fetchone()
        return Wake(
            up=procs.resumes(self.session_id),
            do_not_resume=lifetime_store.do_not_resume(self.conn, self.session_id),
            used=used,
        )

    def compare_and_set(self, expected: Wake, new: Wake) -> bool:
        del expected, new  # wakes run one at a time, and the host refuses a second session
        self.resume()
        return True


def wake(params: dict[str, Any], ctx: Ctx) -> dict[str, Any]:
    """Resume a session that has no running process so it can read its waiting messages.

    Refuses when: no workspace open, load is over core count, no transcript,
    folder gone, a process already resumes the session, or the hourly rate
    limit is hit.
    """
    from . import config, in_use, store
    from .roles_keep import workspace_open

    session_id = params.get("session_id")
    message_id = params.get("message_id")
    sender = params.get("_from_handle") or "an agent"

    if not isinstance(session_id, str) or not session_id:
        raise Reject("params.session_id is required")

    if not workspace_open():
        raise Reject("no workspace open — cannot wake a session without a visible terminal")

    if os.getloadavg()[0] > (os.cpu_count() or 1):
        raise Reject("load average is over core count — refusing to start another session")

    with store.connect() as conn:
        row = store.get_session(conn, session_id)
        if row is None:
            raise Reject(f"session {session_id!r} not found")

        cwd = str(row["cwd"] or "")
        if not cwd or not Path(cwd).is_dir():
            raise Reject(f"session folder does not exist: {cwd!r}")

        max_ph = config.wake_max_per_hour()
        if max_ph == 0:
            raise Reject("wake is disabled ([wake] max_per_hour = 0)")

        prompt = _WAKE_PROMPT.format(sender=sender, message_id=message_id or "")

        def resume() -> None:
            ctx.log(f"  waking {session_id[:8]} in {cwd}")
            if why := in_use.start_resumed(session_id, cwd, prompt):
                raise Reject(f"cannot resume session {session_id[:8]}: {why}")

        state = _WakeStore(conn, session_id, resume)
        from musil.machine import Machine, Refused  # here: REL-13

        from .wake_model import model

        try:
            Machine(model(max_ph), state).apply("wake")
        except Refused:
            seen = state.load()
            if seen.up:
                return {"ok": False, "reason": f"a process already runs --resume {session_id[:8]}"}
            if seen.do_not_resume:
                msg = f"session {session_id[:8]} was ended: resume it yourself"
                raise Reject(msg) from None
            msg = f"rate limit: {seen.used} wakes of this session in the last hour "
            raise Reject(msg + f"(max_per_hour={max_ph})") from None

    return {"ok": True, "resumed": session_id[:8]}


# --------------------------------------------------------------------------- #
# Registry
# --------------------------------------------------------------------------- #
ACTIONS: dict[str, Callable[[dict[str, Any], Ctx], dict[str, Any]]] = {
    "push": push,
    "spawn": spawn,
    "ask": ask,
    "pair": pair,
    "wake": wake,
}
