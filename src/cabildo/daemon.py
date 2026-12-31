"""The deterministic entity: drains the intents queue, one action per lane at a time.

Pushing is a serial operation per repo: two pushes from one repo race (rebase
under rebase, index.lock). Pushes from different repos cannot conflict, so each
repo is its own lane and lanes run in parallel on worker threads.
``store.take_next_intent`` never hands out a second intent from a busy lane,
in one atomic UPDATE, so there is no lease to expire.

    python -m cabildo.daemon                 # dry run: everything but the push
    python -m cabildo.daemon --allow-push    # actually push
    python -m cabildo.daemon --once          # drain what's queued, then exit

Results go back three ways: the intent row (authoritative), a line on stdout,
and a message on the bus to the requester (so an agent learns its push failed
without polling).
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import (
    actions,
    broker,
    ci_watch,
    config,
    desktop,
    feeds,
    finishing,
    gateway,
    gitlab,
    grant_prompt,
    health,
    host_client,
    idle_stop,
    improve,
    joblog,
    jupyter,
    lan,
    metrics,
    monitor,
    names,
    names_file,
    prompts,
    record,
    role_tools,
    roles_keep,
    roles_poke,
    roles_watch,
    store,
    upgrade,
    wake_notify,
)

# A 'running' intent older than this means the daemon died holding it.
STALE_AFTER = actions.GATE_TIMEOUT + 300
# How often the daemon looks for reviewed proposals to show (improve.py).
IMPROVE_POPUP_EVERY = 60.0
# How long exit waits for running actions before failing them.
WORKER_JOIN_TIMEOUT = 30.0
#: ``main`` returns this after SIGHUP, once no intent is running: ``run`` then re-executes the
#: daemon with the same arguments, so the same process id carries new code (``cabildo service reload``).
RELOAD_EXIT = 75
JUPYTER_EVERY = 15.0  # seconds between passes over the configured Jupyter runners
ROLES_KEEP_EVERY = 60.0  # seconds between passes that start sessions for roles short of keep
GATEWAY_DRAIN = gateway.DRAIN_S  # how long a reload waits for open gateway requests
RELOAD_LOG_EVERY = 60.0  # how often a draining daemon says what it waits for
# How often the poll loop sweeps for sessions whose owning claude died without
# firing the SessionEnd hook. Cheap (one os.kill per active session) but not
# worth doing on every 2s tick.
REAP_SESSIONS_EVERY = 60.0
NAMES_EVERY = names_file.SYNC_EVERY_S  # how often the names file is brought up to date
# How often to sweep opted-in transcripts into the DB. Cheap (each pass reads
# only the new bytes since the last cursor), so a short cadence keeps the record
# close to live without polling the queue any harder.
RECORD_MESSAGES_EVERY = 15.0
METRICS_EVERY = 3600.0  # seconds between prunes of the hook telemetry file
# How often to sample the machine. A /proc walk is ~10ms, but the conditions it
# raises are told to agents once per episode regardless of sample rate, so
# sampling faster buys reaction time and costs nobody context.
MONITOR_EVERY = 30.0
IDLE_STOP_EVERY = 300.0  # seconds between idle-stop sweeps

DAEMON_SESSION = "daemon"
DAEMON_HANDLE = "daemon"


def _pending_for_human(conn, after_id: int, *, everything: bool = False) -> list[dict]:
    """Messages worth interrupting the human for: the ones addressed to him.

    It used to be "addressed to him, OR urgent anywhere", and that second clause was the whole
    problem. `urgent` on the bus means "interrupt the recipient's turn" — it is a property of a
    message to *somebody*, and when that somebody is another agent it is not news for this desk.
    Measured over the last 40 desktop pops: **none** were addressed to him. Twenty were the daemon
    telling an agent its push failed; twenty were five agents on #proj:paas working out which of
    them was writing docs/issues/. All of it was the bus doing its job, and all of it arrived as a
    popup he could not act on.

    An agent that genuinely needs him has a channel that says so — `request(action="ask")`, which
    pops with buttons and waits for an answer. Everything else is readable in `cabildo watch`,
    which is where you go when you want the firehose. `--notify-all` restores the old behaviour for
    anyone who does.
    """
    if everything:
        rows = conn.execute(
            "SELECT * FROM messages WHERE id > ? AND from_session != ? "
            "AND (to_session = ? OR urgent = 1) ORDER BY id",
            (after_id, store.HUMAN_SESSION, store.HUMAN_SESSION),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM messages WHERE id > ? AND from_session != ? AND to_session = ? "
            "ORDER BY id",
            (after_id, store.HUMAN_SESSION, store.HUMAN_SESSION),
        ).fetchall()
    return [store._msg_dict(r) for r in rows]


def _worker_name() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


#: What the requester of an intent reads when the daemon stopped in the middle of it.
INTERRUPTED = (
    "the daemon stopped while this intent ran, so it did not finish. Check what reached the "
    "remote, then queue it again. `cabildo service reload` restarts the daemon without this: it "
    "waits for running intents."
)


def _running_workers(conn) -> dict[str, bool]:
    """Each worker of this host that holds a 'running' intent -> whether its process lives."""
    host = socket.gethostname()
    found: dict[str, bool] = {}
    for (w,) in conn.execute(
        "SELECT DISTINCT worker FROM intents WHERE status='running' AND worker LIKE ?",
        (host + ":%",),
    ).fetchall():
        pid = str(w).rsplit(":", 1)[-1]
        if pid.isdigit():
            found[str(w)] = int(pid) == os.getpid() or store._pid_alive(int(pid))
    return found


#: Features already reported as off, so each is logged once.
_OFF: set[str] = set()


def _off(feature: str, exc: ImportError) -> None:
    """A library this feature needs is missing or has the wrong version (REL-13)."""
    if feature not in _OFF:
        _OFF.add(feature)
        _log(f"{feature} is off, the rest keeps running: {exc}", "error")


def _start_wan() -> Any:
    try:
        from . import wan
    except ImportError as exc:
        _off("wan sync", exc)
        return None
    return wan.start_service(_log)


def _fail_interrupted(conn, older_than: float, *, worker: str | None = None) -> int:
    """Fail the intents left 'running' and tell each requester (#65). Returns how many.

    A push is queued again instead, and nobody is told: its result comes when it ran.

    By age, an intent of a daemon that still runs on this host is left alone.
    """
    alive = tuple(w for w, lives in _running_workers(conn).items() if lives)
    try:
        failed = store.reap_stale_intents(conn, older_than, worker=worker, alive=alive)
    except ImportError as exc:
        _off("the intent queue", exc)
        return 0
    for intent in failed:
        if intent.get("from_session"):
            _report(conn, intent, "failed", {"ok": False, "reason": INTERRUPTED})
    return len(failed)


def _reap_dead_workers(conn) -> int:
    """Fail 'running' intents taken by a daemon on this host whose process is gone.

    A restart (systemd stop, a crash) can skip the exit-time reap, and the age-based
    reap waits ``STALE_AFTER`` (35 min) while the row blocks its lane.
    """
    return sum(
        _fail_interrupted(conn, 0, worker=w)
        for w, lives in _running_workers(conn).items()
        if not lives
    )


def _metrics_pass() -> None:
    """One prune of the hook telemetry file. A failure is logged, never raised."""
    try:
        metrics.tick(time.time())
    except Exception as e:  # telemetry upkeep must not kill the daemon
        _log(f"metrics: {type(e).__name__}: {e}", "warning")


# journald reads these prefixes from stdout when the daemon runs as a service, so
# `journalctl --user -u cabildo-daemon -p warning` lists only the lines that matter.
_JOURNAL_PRIORITY = {"warning": "<4>", "error": "<3>"}


_repeats = joblog.Hourly()


def _log(msg: str, level: str = "info") -> None:
    """Print one log line. ``level`` is ``info``, ``warning`` or ``error``: a line that is not
    ``info`` says its level after the time, and the journal gets its priority; the same such line
    is printed once an hour.
    """
    if level != "info" and not _repeats.due(msg, time.monotonic()):
        return
    prefix = _JOURNAL_PRIORITY.get(level, "") if os.environ.get("JOURNAL_STREAM") else ""
    tag = "" if level == "info" else f"{level.upper()} "
    print(f"{prefix}{time.strftime('%H:%M:%S')} {tag}{msg}", flush=True)


def _report(conn, intent: dict, status: str, result: dict) -> None:
    """Tell the requester what happened, on the bus, as a DM."""
    ok = result.get("ok")
    head = (
        "⌛"
        if result.get("expired")
        else ("✅" if (ok and result.get("pushed")) else ("⚠️" if ok else "❌"))
    )
    body = [
        f"{head} intent #{intent['id']} `{intent['action']}` → {status}",
        result.get("reason") or "",
    ]
    if result.get("pushed"):
        body.append(
            f"pushed {result.get('head')} on {result.get('target')} (gate: {result.get('gate')})"
        )
    if result.get("pushed") and result.get("local_behind"):
        body.append(f"⚠ {result.get('local_sync')}")
    if result.get("pushed") and result.get("pre_push") == "skipped":
        body.append(
            "⚠ the repo's pre-push hook did NOT run (the push used --no-verify). Anything only "
            "that hook checks was not checked by this push; set [push].verify = true to run it."
        )
    if result.get("pushed") and result.get("gate") == "ABSENT":
        # Only for a real push: on a dry run nothing was pushed, so "pushed on
        # your word alone" would be doubly wrong (issue #15).
        body.append(
            f"⚠ NOTHING WAS VERIFIED: no {actions.GATE_PATH} in this repo. The "
            "daemon pushed on your word alone."
        )
    try:
        store.post_message(
            conn,
            from_session=DAEMON_SESSION,
            from_handle=DAEMON_HANDLE,
            body="\n".join(b for b in body if b),
            to_session=intent["from_session"],
            project=intent.get("project"),
            # A failed push blocks that agent from idling until it looks. An
            # EXPIRED one does not: urgent mail also pops a desktop notification
            # for the human, and a week-old request nobody is waiting on must not
            # buy itself a popup.
            urgent=not ok and not result.get("expired"),
            # A success never starts a turn: the requester reads it at its next one (BUS-4).
            auto=bool(ok) and status != "unverified",
        )
    except Exception as e:  # a broken report must not poison the queue
        _log(f"  (could not post result: {e})", "warning")


def _age(intent: dict) -> float:
    since = (intent.get("params") or {}).get("_requeued") or intent.get("created_at") or 0
    return max(0.0, time.time() - float(since))


def handle(conn, intent: dict, ctx: actions.Ctx) -> None:
    # An intent is a request about a moment. By the time a daemon comes up after
    # a day off, the target branch has moved, the tree it described is gone, and
    # the agent that asked is dead — so executing the backlog is not obedience,
    # it is acting on stale facts nobody is watching. Refuse, and say why.
    age = _age(intent)
    if ctx.max_intent_age and age > ctx.max_intent_age:
        result = {
            "ok": False,
            "expired": True,
            "reason": f"expired: queued {age / 3600:.1f}h ago, ceiling is "
            f"{ctx.max_intent_age / 3600:.1f}h. Nothing was run — the "
            f"tree and the target branch have moved since. Re-request "
            f"it if you still want it.",
        }
        store.finish_intent(conn, intent["id"], status="expired", result=result)
        _log(f"⌛ #{intent['id']} {intent['action']} expired ({age / 3600:.1f}h old)")
        _report(conn, intent, "expired", result)
        return

    fn = actions.ACTIONS.get(intent["action"])
    if fn is None:
        result = {
            "ok": False,
            "reason": f"unknown action {intent['action']!r}; allowed: {sorted(actions.ACTIONS)}",
        }
        store.finish_intent(conn, intent["id"], status="rejected", result=result)
        _report(conn, intent, "rejected", result)
        return

    _log(
        f"▶ #{intent['id']} {intent['action']} from {intent['from_handle'] or names.robot_name(intent['from_session'])}"
    )
    # Every line the action logs carries the intent id, so one push can be followed in the log.
    ctx = replace(ctx, log=lambda m, i=intent["id"]: _log(f"#{i} {m.strip()}"))
    try:
        result = fn(intent["params"], ctx)
        # An action may name its own terminal status (e.g. push distinguishes a
        # dry run from a real pushing, so `done` always means "on the remote").
        status = result.get("status") or ("done" if result.get("ok") else "failed")
    except actions.Reject as e:
        result, status = {"ok": False, "reason": str(e)}, "rejected"
    except Exception as e:  # never let one bad intent kill the daemon
        result, status = {"ok": False, "reason": f"{type(e).__name__}: {e}"}, "failed"

    if not store.finish_intent(conn, intent["id"], status=status, result=result):
        _log(f"■ #{intent['id']} {status}, but it was already failed and reported")
        return
    took = f" in {time.time() - intent['started_at']:.0f}s" if intent.get("started_at") else ""
    _log(
        f"■ #{intent['id']} {status}{took}: {str(result.get('reason') or '')[:120]}",
        "info" if status in ("done", "unverified") else "warning",
    )
    _report(conn, intent, status, result)
    _start_ci_watch(intent, result)


def _start_ci_watch(intent: dict, result: dict) -> None:
    """After a verified push, report how its GitLab pipeline ended to the requester on a thread."""
    sha, url = result.get("sha"), result.get("remote_url")
    if result.get("pushed") is not True or not sha or not url:
        return
    if config.ci_poll() > 0:
        return  # the GitLab poller reports this pipeline, to the same pusher
    timeout = config.push_ci_watch(str(intent["params"].get("cwd") or "") or None)
    if timeout <= 0:
        return
    threading.Thread(
        target=_ci_watch_thread, args=(intent, str(url), str(sha), timeout), daemon=True
    ).start()


def _ci_watch_thread(intent: dict, url: str, sha: str, timeout: float) -> None:
    try:
        report = ci_watch.watch(url, sha, timeout=timeout, glab=gitlab.api)
        if report is None:
            return
        conn = store.connect()
        try:
            to = gitlab.recipient(conn, intent["from_session"])
            if to is None:
                return
            store.post_message(
                conn,
                from_session=DAEMON_SESSION,
                from_handle=DAEMON_HANDLE,
                body=report.body,
                to_session=to[0],
                project=intent.get("project"),
                urgent=to[1] and not report.passed,
                auto=report.passed,
            )
        finally:
            conn.close()
    except Exception as e:  # a broken watch must not touch the daemon
        _log(f"  (ci watch for {sha[:12]} failed: {type(e).__name__}: {e})", "warning")


def _end_answered() -> None:
    """End the started sessions whose starter has the answer. A failure is logged."""
    try:
        conn = store.connect()
        try:
            finishing.tick(conn, log=_log)
        finally:
            conn.close()
    except Exception as e:  # must not stop the other jobs of the keep thread
        _log(f"finishing: {type(e).__name__}: {e}", "warning")


def _reconcile(conn, *, lost: bool) -> None:
    """End the sessions whose process is gone (LIFE-3). A failure is logged."""
    try:
        from . import lifetime_store  # here: a wrong musil must not stop the daemon (REL-13)

        gone = lifetime_store.reconcile(conn, lost=lost)
        if gone:
            how = "lost" if lost else "over"
            _log(f"lifetime: {len(gone)} session(s) with no process are {how}", "warning")
    except Exception as e:  # the daemon starts without it
        _log(f"lifetime: {type(e).__name__}: {e}", "warning")


def _life_pass(notifying: bool) -> None:
    """End the sessions whose process is gone and report the failed and stuck ones (LIFE-3)."""

    def notify(summary: str, body: str) -> None:
        if notifying:
            desktop.notify(summary, body, urgent=True)

    try:
        from . import life_reports  # here: a wrong musil must not stop the daemon (REL-13)

        conn = store.connect()
        try:
            _reconcile(conn, lost=False)
            life_reports.report(conn, notify)
        finally:
            conn.close()
    except Exception as e:  # a report must not kill the daemon
        _log(f"lifetime reports: {type(e).__name__}: {e}", "warning")


def _report_prompts(notifying: bool) -> None:
    """Report the hosted sessions that wait at a permission prompt. A failure is logged."""

    def notify(summary: str, body: str) -> None:
        if notifying:
            desktop.notify(summary, body, urgent=True)

    try:
        conn = store.connect()
        try:
            hosted = host_client.list_sessions()
            prompts.report(conn, hosted, notify)
            prompts.report_interrupts(conn, hosted)
        finally:
            conn.close()
    except Exception as e:  # a report must not kill the daemon
        _log(f"prompts: {type(e).__name__}: {e}", "warning")


def _ci_poll_thread() -> None:
    try:
        conn = store.connect()
        try:
            gitlab.poll(conn, log=_log)
        finally:
            conn.close()
    except Exception as e:  # a broken poll must not touch the daemon
        _log(f"gitlab poll failed: {type(e).__name__}: {e}", "warning")


def _handle_on_thread(intent: dict, ctx: actions.Ctx) -> None:
    """Run one intent on a worker thread; sqlite connections are per-thread.

    Any error before ``handle`` finishes the row (opening the DB can time out
    under write load) fails the intent here: a row left 'running' blocks its lane.
    """
    try:
        conn = store.connect()
        try:
            handle(conn, intent, ctx)
        finally:
            conn.close()
    except Exception as e:
        _log(f"■ #{intent['id']} failed outside the action: {type(e).__name__}: {e}", "warning")
        try:
            conn = store.connect()
            try:
                row = conn.execute(
                    "SELECT status FROM intents WHERE id=?", (intent["id"],)
                ).fetchone()
                if row is not None and row["status"] == "running":
                    store.finish_intent(
                        conn,
                        intent["id"],
                        status="failed",
                        result={"ok": False, "reason": f"{type(e).__name__}: {e}"},
                    )
            finally:
                conn.close()
        except Exception as e2:
            _log(f"■ #{intent['id']} could not be marked failed: {e2}", "warning")


def _run_broker(address: str, stop: threading.Event, ready: threading.Event) -> None:
    """Serve the broker socket, logging a bind failure instead of dying silently."""
    try:
        broker.serve(address, ready=ready, stop=stop)
    except Exception as e:  # a broker that cannot bind must not take the daemon down
        _log(f"broker: cannot serve on {address}: {type(e).__name__}: {e}", "warning")


def info_path() -> Path:
    """Where the running daemon records which build it is, for ``cabildo doctor``."""
    return store.home() / "daemon.json"


def _write_info() -> None:
    from . import __version__

    info = {
        "pid": os.getpid(),
        "version": __version__,
        "exe": sys.executable,
        "started_at": time.time(),
    }
    try:
        info_path().write_text(json.dumps(info))
    except OSError as e:  # doctor then says "unknown"; the daemon does not need this
        _log(f"cannot write {info_path()}: {e}", "warning")


def _reload_when_upgraded(reloading: threading.Event) -> None:
    """Ask for a reload, as SIGHUP does, when newer cabildo code is installed.

    The reload waits for running intents, then starts again on the new code. Without it a daemon
    keeps the code it started with and fails on a database that a newer cabildo upgraded.
    """
    if not reloading.is_set() and upgrade.newer_code_installed("cabildo.daemon"):
        _log("upgrade: newer code is installed, reloading when the running intents end")
        reloading.set()


def _on_sighup(reloading: threading.Event) -> signal.Handlers | Callable[..., object] | int | None:
    """Make SIGHUP ask for a reload. Returns the old handler, or None where it cannot be set.

    A signal handler can only be set from the main thread, so a daemon run on another thread
    (a test) is not reloadable.
    """
    if threading.current_thread() is not threading.main_thread():
        return None
    return signal.signal(signal.SIGHUP, lambda _sig, _frame: reloading.set())


def run(argv: list[str] | None = None) -> int:
    """``main``, then, after a reload request, the same command line again in this process."""
    code = main(argv)
    if code == RELOAD_EXIT:
        sys.stdout.flush()
        os.execv(sys.executable, sys.orig_argv)  # noqa: S606
    return code


def main(argv: list[str] | None = None, *, stop: threading.Event | None = None) -> int:
    p = argparse.ArgumentParser(prog="cabildo-daemon", description=(__doc__ or "").split("\n")[0])
    p.add_argument(
        "--allow-push",
        action="store_true",
        help="actually push. Without it, push stops before the push and reports.",
    )
    p.add_argument(
        "--allow-spawn",
        action="store_true",
        help="actually launch agents. Without it, spawn builds the worktree, "
        "proves it works, and cleans up.",
    )
    p.add_argument("--max-agents", type=int, default=3, help="concurrent spawned agents")
    p.add_argument(
        "--max-depth",
        type=int,
        default=2,
        help="how deep spawn chains may go (you→agent is depth 1, its helper is 2)",
    )
    p.add_argument(
        "--budget",
        type=float,
        default=0.0,
        help="weighted-token ceiling over --budget-days; refuse to spawn past it. "
        "0 disables the throttle.",
    )
    p.add_argument("--budget-days", type=float, default=7.0, help="window for --budget")
    p.add_argument(
        "--max-intent-age",
        type=float,
        default=2.0,
        help="hours a queued intent may wait before the daemon refuses "
        "it instead of running it (0 disables)",
    )
    p.add_argument(
        "--save-messages",
        action="store_true",
        help="record conversation turns into the bus DB for projects that set "
        "[record] messages = true. Off by default; text stays local (never uplinked).",
    )
    p.add_argument("--once", action="store_true", help="drain the queue and exit")
    p.add_argument("--interval", type=float, default=2.0, help="poll seconds")
    p.add_argument(
        "--notify-all",
        action="store_true",
        help="pop a desktop notification for urgent traffic between agents too. "
        "Off by default: measured over 40 pops, none were addressed to the "
        "human. Use `cabildo watch` for the firehose.",
    )
    p.add_argument(
        "--no-notify",
        action="store_true",
        help="don't pop desktop notifications for messages addressed to you",
    )
    p.add_argument(
        "--no-monitor",
        action="store_true",
        help="don't watch this machine's memory / leftover processes",
    )
    p.add_argument(
        "--monitor-every",
        type=float,
        default=MONITOR_EVERY,
        help=f"seconds between machine samples (default: {MONITOR_EVERY:g})",
    )
    p.add_argument(
        "--mem-warn",
        type=float,
        default=monitor.Thresholds.warn_pct,
        help="%% RAM available below which agents are told to be careful",
    )
    p.add_argument(
        "--mem-critical",
        type=float,
        default=monitor.Thresholds.critical_pct,
        help="%% RAM available below which agents are told to stop starting things",
    )
    p.add_argument(
        "--orphan-mb",
        type=int,
        default=monitor.Thresholds.orphan_rss_mb,
        help="ignore leftover processes smaller than this",
    )
    p.add_argument(
        "--workers",
        type=int,
        default=4,
        help="intents run at the same time, at most one per lane (a push per project)",
    )
    p.add_argument(
        "--broker",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="serve the bus over a local unix socket so MCP/hook clients can use it "
        "instead of opening the DB directly (default on; --no-broker to disable)",
    )
    p.add_argument(
        "--gateway",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="serve the local gateway for Claude Code when [gateway] is configured "
        "(default on; --no-gateway to disable)",
    )
    p.add_argument(
        "--jupyter",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="start the Jupyter runners with autostart in the config, start them again when "
        "they end, and pause one over its memory_max (default on; --no-jupyter to disable)",
    )
    p.add_argument(
        "--broker-socket",
        default=broker.socket_path(),
        help="unix socket path for the broker (default: <home>/bus.sock)",
    )
    args = p.parse_args(argv)
    if args.workers < 1:
        p.error("--workers must be at least 1")

    worker = _worker_name()
    conn = store.connect()
    store.register_session(conn, DAEMON_SESSION, cwd=os.getcwd())
    store.set_handle(conn, DAEMON_SESSION, DAEMON_HANDLE)

    # dead workers first: their rows are reported whatever their age
    n = _reap_dead_workers(conn) + _fail_interrupted(conn, STALE_AFTER)
    if n:
        _log(f"failed {n} stale intent(s) left 'running' by a dead daemon", "warning")
    store.join_room_all(conn)
    _reconcile(conn, lost=True)  # before anything resumes a conversation (LIFE-3)

    ctx = actions.Ctx(
        worker=worker,
        allow_push=args.allow_push,
        allow_spawn=args.allow_spawn,
        max_agents=args.max_agents,
        max_depth=args.max_depth,
        budget=args.budget,
        budget_days=args.budget_days,
        max_intent_age=args.max_intent_age * 3600.0,
        save_messages=args.save_messages,
        log=_log,
    )

    notifying = not args.no_notify and desktop.available()
    if not args.no_notify and not notifying:
        _log("desktop notifications unavailable (no session bus or no notify-send)")
    # Only notify about what arrives from now on: replaying a day of backlog as
    # popups the moment the daemon starts is a good way to get it turned off.
    row = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM messages").fetchone()
    last_msg = row["m"]

    thresholds = monitor.Thresholds(
        warn_pct=args.mem_warn,
        critical_pct=args.mem_critical,
        orphan_rss_mb=args.orphan_mb,
    )

    _log(
        f"daemon {worker} up · actions={sorted(actions.ACTIONS)} · "
        f"push={'ENABLED' if args.allow_push else 'dry-run'} · "
        f"spawn={'ENABLED' if args.allow_spawn else 'dry-run'} "
        f"(≤{args.max_agents} agents, depth ≤{args.max_depth}) · "
        f"notify={'on' if notifying else 'off'} · "
        f"record={'ON' if args.save_messages else 'off'} · "
        f"monitor={'off' if args.no_monitor else 'mem<%g%%/%g%% every %gs' % (args.mem_warn, args.mem_critical, args.monitor_every)} · "
        f"budget={'%.0f/%gd' % (args.budget, args.budget_days) if args.budget else 'none'} · "
        f"intent age ≤{'%gh' % args.max_intent_age if args.max_intent_age else 'unbounded'}"
    )

    # What is already in the queue, before touching any of it. A daemon coming up
    # with push enabled onto a backlog it did not queue is the moment to be loud.
    waiting = store.count_pending_intents(conn)
    if waiting:
        stale = store.count_pending_intents(conn, older_than=ctx.max_intent_age)
        fresh = waiting - stale if ctx.max_intent_age else waiting
        _log(f"queue: {waiting} pending — {stale} will be refused as expired, {fresh} will be RUN")

    # The daemon owns the DB, so it is also the broker: serve the local socket on
    # its own thread (with its own connection) so MCP/hook clients can route
    # through it. --once is a drain-and-exit run, so it never bothers.
    broker_stop = threading.Event()
    broker_thread: threading.Thread | None = None
    if args.broker and not args.once:
        ready = threading.Event()
        broker_thread = threading.Thread(
            target=_run_broker, args=(args.broker_socket, broker_stop, ready), daemon=True
        )
        broker_thread.start()
        _log(
            f"broker listening on {args.broker_socket}"
            if ready.wait(timeout=5)
            else f"broker: not yet listening on {args.broker_socket}"
        )

    if not args.once:
        _write_info()
    lan_service = None if args.once else lan.start_service(_log)
    if notifying and not args.once:
        try:
            n = grant_prompt.reprompt_pending(conn)
        except ImportError as exc:
            _off("access requests", exc)
            n = 0
        if n:
            _log(f"🔐 {n} pending access request(s) shown again with Grant / Deny")
    wan_service = None if args.once else _start_wan()
    gateway_service = gateway.start_service(_log) if args.gateway and not args.once else None
    handing_off = False
    reload_since = 0.0

    store_max_gates = config.push_gates()
    workers: list[threading.Thread] = []
    last_reap = 0.0
    last_monitor = 0.0
    last_record = 0.0
    last_ci = 0.0
    last_improve = 0.0
    last_names = 0.0
    last_jupyter = 0.0
    last_health = 0.0
    last_metrics = 0.0
    metrics_thread: threading.Thread | None = None
    jupyter_supervisor = jupyter.Supervisor(_log)
    jupyter_thread: threading.Thread | None = None
    wait_for_workspace = config.roles_wait_for_workspace()
    keep_supervisor = roles_keep.Supervisor(
        _log, workspace=roles_keep.workspace_open if wait_for_workspace else None
    )
    poke_supervisor = roles_poke.Supervisor(_log)
    feed_supervisor = feeds.Supervisor(_log)
    tools_worker = role_tools.Worker(_log)
    job_report = joblog.Report(_log)
    watchdog = roles_watch.Watchdog(
        _log,
        (lambda summary, body: desktop.notify(summary, body, urgent=True)) if notifying else None,
        workspace=roles_keep.workspace_open if wait_for_workspace else None,
    )
    loops = {"keep": keep_supervisor, "poke": poke_supervisor, "feeds": feed_supervisor}
    last_keep = 0.0
    keep_thread: threading.Thread | None = None
    last_idle_stop = 0.0
    shown_proposals: set[int] = set()
    ci_every = 0.0 if args.once else config.ci_poll()
    ci_thread: threading.Thread | None = None
    reloading = threading.Event()
    last_drain_log = 0.0
    old_hup = _on_sighup(reloading) if not args.once else None
    try:
        while True:
            if stop is not None and stop.is_set():
                return 0
            # Intents in different lanes (a push per project) run in parallel;
            # take_next_intent never hands out a second one from a busy lane.
            workers = [t for t in workers if t.is_alive()]
            if reloading.is_set():
                # SIGHUP: take no new intent, let the running ones finish, then start over.
                # The gateway stops accepting but keeps its socket, so new connections wait in
                # the backlog; its open requests get GATEWAY_DRAIN seconds.
                if gateway_service is not None and not reload_since:
                    reload_since = time.monotonic()
                    gateway_service.pause()
                open_requests = gateway_service.active if gateway_service else 0
                if open_requests and time.monotonic() - reload_since > GATEWAY_DRAIN:
                    _log(f"reload: cutting {open_requests} gateway request(s) still open")
                    open_requests = 0
                if not workers and not open_requests:
                    _log("reload: nothing is running, restarting on the new code")
                    handing_off = True
                    return RELOAD_EXIT
                if time.monotonic() - last_drain_log >= RELOAD_LOG_EVERY:
                    last_drain_log = time.monotonic()
                    _log(
                        f"reload: waiting for {len(workers)} running intent(s) "
                        f"and {open_requests} gateway request(s) to finish"
                    )
            elif len(workers) < args.workers:
                try:
                    intent = store.take_next_intent(conn, worker, store_max_gates)
                except ImportError as exc:
                    _off("the intent queue", exc)
                    intent = None
                if intent is not None:
                    t = threading.Thread(target=_handle_on_thread, args=(intent, ctx), daemon=True)
                    t.start()
                    workers.append(t)
                    continue
            if notifying:
                for m in _pending_for_human(conn, last_msg, everything=args.notify_all):
                    last_msg = m["id"]
                    if grant_prompt.prompt(m) or desktop.notify_message(m):
                        _log(f"🔔 {m['from_display']}: {str(m['body'])[:60]!r}")
            now = time.monotonic()
            if now - last_reap >= REAP_SESSIONS_EVERY:
                last_reap = now
                stale = _fail_interrupted(conn, STALE_AFTER)
                if stale:
                    _log(
                        f"failed {stale} intent(s) stuck in 'running' past {STALE_AFTER}s",
                        "warning",
                    )
                dead = store.reap_dead_sessions(conn)
                if dead:
                    _log(f"reaped {dead} session(s) whose claude process is gone")
                old = store.prune_claims(conn)
                if old:
                    _log(f"deleted {old} claim(s) that expired over a day ago")
            # Sample the machine and tell the fleet what changed. Reaping runs
            # first on purpose: a session ended a moment ago is what turns its
            # leftover processes into orphans.
            if not args.no_monitor and now - last_monitor >= args.monitor_every:
                last_monitor = now
                try:
                    for line in monitor.sweep(conn, thresholds, source=f"daemon:{worker}"):
                        _log(line)
                except Exception as e:  # a bad /proc read must not kill the daemon
                    _log(f"monitor: {type(e).__name__}: {e}", "warning")
            if notifying and now - last_improve >= IMPROVE_POPUP_EVERY:
                last_improve = now
                try:
                    n = improve.prompt_waiting(conn, shown_proposals)
                    if n:
                        _log(f"🧭 {n} proposal(s) shown with Approve / Reject")
                except Exception as e:  # a bad proposals row must not kill the daemon
                    _log(f"improve: {type(e).__name__}: {e}", "warning")
            if not args.once and now - last_names >= NAMES_EVERY:
                last_names = now
                names_file.sync(conn, _log)
            # starting a runner can take minutes (uv builds its environment): not in this loop
            if (
                args.jupyter
                and not args.once
                and not reloading.is_set()
                and now - last_jupyter >= JUPYTER_EVERY
                and not (jupyter_thread and jupyter_thread.is_alive())
            ):
                last_jupyter = now
                jupyter_thread = threading.Thread(target=jupyter_supervisor.tick, daemon=True)
                jupyter_thread.start()
            if (
                not args.once
                and not reloading.is_set()
                and now - last_keep >= ROLES_KEEP_EVERY
                and not (keep_thread and keep_thread.is_alive())
            ):
                last_keep = now
                keep_thread = threading.Thread(
                    target=lambda: (
                        _report_prompts(notifying),
                        _life_pass(notifying),
                        _end_answered(),
                        keep_supervisor.tick(),
                        poke_supervisor.tick(),
                        feed_supervisor.tick(),
                        watchdog.tick(loops),
                        job_report.tick(),
                        _reload_when_upgraded(reloading),
                        wake_notify.notify_waiting_senders(),
                    ),
                    daemon=True,
                )
                keep_thread.start()
            if not args.once:
                tools_worker.tick()  # claims queued role tool calls; each runs in its own thread
            if not args.once and now - last_health >= health.SAMPLE:
                last_health = now
                try:
                    health.tick(conn, time.time())
                except Exception as e:  # health notes must not kill the daemon
                    _log(f"health: {type(e).__name__}: {e}", "warning")
            if (
                not args.once
                and now - last_metrics >= METRICS_EVERY
                and not (metrics_thread and metrics_thread.is_alive())
            ):
                last_metrics = now
                metrics_thread = threading.Thread(target=_metrics_pass, daemon=True)
                metrics_thread.start()
            if ctx.save_messages and now - last_record >= RECORD_MESSAGES_EVERY:
                last_record = now
                record.ingest(conn, log=_log)
            if not args.once and now - last_idle_stop >= IDLE_STOP_EVERY:
                last_idle_stop = now
                idle_stop.tick()
            # GitLab polls run on a thread with their own connection: a slow API
            # must not hold up the intent queue. One poll at a time.
            if ci_every and now - last_ci >= ci_every and not (ci_thread and ci_thread.is_alive()):
                last_ci = now
                ci_thread = threading.Thread(target=_ci_poll_thread, daemon=True)
                ci_thread.start()
            if args.once:
                if workers:
                    for t in workers:
                        t.join()
                    continue
                _log("queue empty — exiting")
                return 0
            store.touch(conn, DAEMON_SESSION)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        _log("bye")
        return 0
    finally:
        if old_hup is not None:
            signal.signal(signal.SIGHUP, old_hup)
        # Let running actions finish, then fail what is still running: a row
        # left 'running' blocks its lane until a reaper sees it.
        deadline = time.monotonic() + WORKER_JOIN_TIMEOUT
        for t in workers:
            t.join(timeout=max(0.0, deadline - time.monotonic()))
        if any(t.is_alive() for t in workers):
            n = _fail_interrupted(conn, 0, worker=worker)
            if n:
                _log(f"failed {n} intent(s) still running at exit", "warning")
        if lan_service is not None:
            lan_service.close()
        if wan_service is not None:
            wan_service.close()
        if gateway_service is not None:
            if handing_off:
                gateway_service.handoff()
            else:
                gateway_service.close()
        broker_stop.set()
        if broker_thread is not None:
            broker_thread.join(timeout=2)


if __name__ == "__main__":
    sys.exit(run())
