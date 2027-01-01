"""Human console for the cabildo bus: watch what the agents say, and say
things back deterministically.

The MCP tools only exist inside an agent's session, which makes the human a
second-class citizen on his own bus: to post you had to ask an agent to post for
you, and to read you had to ask an agent to read. This module talks to the same
SQLite file directly, so it works from any terminal, needs nothing running, and
is unaffected by whether any agent happens to be awake.

    python -m cabildo.cli watch                 # full-screen chatroom (on a tty)
    python -m cabildo.cli watch --no-input      # plain tail, as before
    python -m cabildo.cli watch -t proj:paas    # talk to one channel
    python -m cabildo.cli say "api is green"     # post to #general as @jorge
    python -m cabildo.cli say "stop" -u         # urgent: agents can't idle on it
    python -m cabildo.cli say "hi" --to uptime  # direct message
    python -m cabildo.cli agents                # who's on the bus
    python -m cabildo.cli sessions              # your Claude sessions here, to resume a lost one
    python -m cabildo.cli log -n 30             # recent history, then exit
    python -m cabildo.cli spawn qa "audit the gate" -r ~/repo   # queue an agent
    python -m cabildo.cli fleet                 # spawn ledger: who begat whom
    python -m cabildo.cli mem                   # RAM, attributed to the agents holding it
    python -m cabildo.cli load                  # CPU, heat and power, attributed to agents
    python -m cabildo.cli conditions            # what the fleet is being told right now
    python -m cabildo.cli alert "CI is down"    # nudge every session on this machine
    python -m cabildo.cli cost -d 7 --rate 3    # what running cabildo cost you
    python -m cabildo.cli add -p paas .          # put this folder on the bus (name + .mcp.json)
    python -m cabildo.cli viewer                  # read-only web view of the local bus on localhost
    python -m cabildo.cli doctor                   # verify the install + flag platform gaps
    python -m cabildo.cli service install        # run the daemon as a systemd --user service

Stdlib only, like the rest of the package.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import __version__, config, metrics, names, store
from .store import HUMAN_HANDLE, HUMAN_SESSION


# --------------------------------------------------------------------------- #
# Presentation
# --------------------------------------------------------------------------- #
class C:
    """ANSI colors, disabled when not a tty or when NO_COLOR is set."""

    on = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    DIM = "\033[2m" if on else ""
    BOLD = "\033[1m" if on else ""
    RED = "\033[31m" if on else ""
    GREEN = "\033[32m" if on else ""
    YELLOW = "\033[33m" if on else ""
    BLUE = "\033[34m" if on else ""
    MAGENTA = "\033[35m" if on else ""
    CYAN = "\033[36m" if on else ""
    OFF = "\033[0m" if on else ""


_SENDER_COLORS = (C.CYAN, C.GREEN, C.MAGENTA, C.BLUE, C.YELLOW)


def _sender_color(name: str) -> str:
    """Stable per-sender color so you can track one agent down the scroll."""
    return _SENDER_COLORS[sum(name.encode()) % len(_SENDER_COLORS)]


def _clock(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S")


def _who(conn, session_id: str) -> str:
    """@handle when the session has one, else its short id."""
    return store.display_name(store.get_session(conn, session_id) if conn else None, session_id)


def render(m: dict, *, conn=None, body_indent: str = "    ") -> str:
    who = m["from_display"]
    dest = _who(conn, m["to_session"]) if m["to_session"] else store.dest_label(m)
    urgent = f" {C.RED}{C.BOLD}⚠ URGENT{C.OFF}" if m["urgent"] else ""
    col = _sender_color(who)
    head = (
        f"{C.DIM}{_clock(m['created_at'])}{C.OFF} "
        f"{col}{C.BOLD}{who}{C.OFF} {C.DIM}→{C.OFF} {dest}{urgent}"
    )
    body = "\n".join(body_indent + ln for ln in m["body"].splitlines())
    return f"{head}\n{body}"


# --------------------------------------------------------------------------- #
# Human identity
# --------------------------------------------------------------------------- #
def ensure_human(conn) -> None:
    """Register the human as a session so agents can DM him and see him listed.
    project_name is left unset: he is not scoped to one repo.
    """
    store.register_session(conn, HUMAN_SESSION, cwd=os.path.expanduser("~"))
    store.set_handle(conn, HUMAN_SESSION, HUMAN_HANDLE)


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def cmd_pair(args) -> int:
    """Pair this machine with another on the LAN through the daemon, the same as the
    MCP ``request("pair")``. Without a PIN: print one to enter on the other machine.
    """
    params: dict[str, Any] = {}
    if args.pin:
        params["pin"] = args.pin
    if args.host:
        params |= {"host": args.host, "port": args.port}
    conn = store.connect()
    ensure_human(conn)
    iid = store.request_intent(
        conn,
        from_session=HUMAN_SESSION,
        from_handle=HUMAN_HANDLE,
        project=None,
        action="pair",
        params=params | {"_from_session": HUMAN_SESSION, "_from_handle": HUMAN_HANDLE},
    )
    end = time.time() + args.wait
    while time.time() < end:
        row = conn.execute("SELECT * FROM intents WHERE id=?", (iid,)).fetchone()
        d = store.intent_dict(row) if row else None
        if d and d["status"] not in ("pending", "running"):
            result = d.get("result") or {}
            print(result.get("reason") or result.get("error") or json.dumps(result))
            return 0 if d["status"] == "done" and result.get("ok", True) else 1
        time.sleep(0.5)
    print(f"no answer from the daemon in {args.wait:.0f}s (is it running? `cabildo doctor`)")
    return 1


def cmd_say(args) -> int:
    body = " ".join(args.text).strip()
    if not body:
        print("nothing to say", file=sys.stderr)
        return 1
    conn = store.connect()
    ensure_human(conn)

    to_session = None
    topic = None
    if args.to:
        to_session = _resolve(conn, args.to)
        if to_session is None:
            print(f"no agent matches '{args.to}' — try `agents`", file=sys.stderr)
            return 1
    else:
        topic = (args.topic or store.DEFAULT_TOPIC).lstrip("#")
        store.ensure_topic(conn, topic, created_by=HUMAN_SESSION)

    mid = store.post_message(
        conn,
        from_session=HUMAN_SESSION,
        from_handle=HUMAN_HANDLE,
        body=body,
        topic=topic,
        to_session=to_session,
        urgent=args.urgent,
    )
    dest = _who(conn, to_session) if to_session else f"#{topic}"
    note = ""
    if args.urgent:
        note = (
            f"\n{C.DIM}urgent: agents with the Stop hook loaded cannot end their turn "
            f"until they read it. Sessions started before the hook, or idle ones, "
            f"still need a nudge (see `/loop`).{C.OFF}"
        )
    print(f"{C.GREEN}sent{C.OFF} #{mid} → {dest}{note}")
    return 0


def _resolve(conn, who: str) -> str | None:
    """Same generosity as the MCP server: exact id, handle, robot name, or short prefix."""
    who = who.lstrip("@")
    if store.get_session(conn, who):
        return who
    row = conn.execute(
        "SELECT session_id FROM sessions WHERE handle=? ORDER BY last_seen_at DESC LIMIT 1",
        (who,),
    ).fetchone()
    if row:
        return row["session_id"]
    by_name = store.session_for_robot_name(conn, who)
    if by_name:
        return by_name
    if len(who) >= 4:
        row = conn.execute(
            "SELECT session_id FROM sessions WHERE session_id LIKE ? "
            "ORDER BY last_seen_at DESC LIMIT 1",
            (who.replace("%", "").replace("_", "") + "%",),
        ).fetchone()
        if row:
            return row["session_id"]
    return None


def _select(conn, topic: str | None, after_id: int, limit: int) -> list[dict]:
    q = "SELECT * FROM messages WHERE id > ?"
    a: list = [after_id]
    if topic:
        q += " AND topic = ?"
        a.append(topic.lstrip("#"))
    q += " ORDER BY id DESC LIMIT ?"
    a.append(limit)
    rows = list(conn.execute(q, a))
    return [store._msg_dict(r) for r in reversed(rows)]


def cmd_watch(args) -> int:
    # On a real terminal, watch is a chatroom: the human reads AND talks from
    # the same screen. Piped (or --no-input), it stays a plain greppable tail.
    # An unset -t falls back to [watch].topic from config (e.g. "project", this
    # repo's own channel), else all channels.
    topic = args.topic or config.watch_topic()
    if getattr(args, "snapshot", False):
        from . import tui

        print(tui.snapshot(topic=topic, tail=args.tail, size=(args.rows, args.cols)))
        return 0
    if sys.stdin.isatty() and sys.stdout.isatty() and not args.no_input:
        from . import tui

        return tui.main(topic=topic, tail=args.tail)
    conn = store.connect()
    scope = f"#{topic.lstrip('#')}" if topic else "all channels"
    print(f"{C.DIM}watching {scope} — ctrl-c to stop{C.OFF}\n")

    backlog = _select(conn, topic, 0, args.tail)
    for m in backlog:
        # flush: stdout is block-buffered when piped, and a tail that only
        # appears once you kill it is useless.
        print(render(m, conn=conn), "\n", flush=True)
    last = backlog[-1]["id"] if backlog else 0
    if not backlog:
        # Don't replay the whole history the first time something arrives.
        row = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM messages").fetchone()
        last = row["m"]

    try:
        while True:
            for m in _select(conn, topic, last, 100):
                print(render(m, conn=conn), "\n", flush=True)
                last = m["id"]
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print(f"{C.DIM}bye{C.OFF}")
        return 0


def cmd_log(args) -> int:
    conn = store.connect()
    msgs = _select(conn, args.topic, 0, args.n)
    if not msgs:
        print(f"{C.DIM}no messages{C.OFF}")
        return 0
    for m in msgs:
        print(render(m, conn=conn), "\n")
    return 0


# --------------------------------------------------------------------------- #
# Push delivery — a machine-readable feed for the bundled Claude Code mod
#
# The MCP tools (inbox/read/send/whoami) only exist inside a live agent turn.
# The push-delivery mod runs OUTSIDE a turn (a $.clock doorbell on an idle
# session), so it needs the same reads/writes as a plain subprocess with JSON
# out and message ids exposed. These four verbs are that surface; they reuse
# the store predicates so the inbox definition stays single-sourced.
# --------------------------------------------------------------------------- #
def _me_session(conn, args) -> str | None:
    """The session acting: an explicit --session wins (the mod learns its id
    once via `whoami` and passes it back, avoiding a pid walk per poll), else
    resolve it the way the git hook does (CABILDO_TAG / CABILDO_SESSION_ID /
    claude-pid ancestry).

    An explicit --session that names no registered session returns None so the
    caller can refuse, rather than silently acting as a ghost session.
    """
    sid = getattr(args, "session", None)
    if sid:
        return sid if store.get_session(conn, sid) is not None else None
    from . import guard

    return guard.resolve_actor(conn).session_id


def cmd_whoami(args) -> int:
    conn = store.connect()
    from . import guard

    sid = guard.resolve_actor(conn).session_id
    row = store.get_session(conn, sid)
    out = {
        "session_id": sid,
        "handle": row["handle"] if row else None,
        "role": row["role"] if row else None,
        "project_name": row["project_name"] if row else None,
        "is_human": sid == HUMAN_SESSION,
        # seed the poller's cursor to "now" so it wakes on what arrives after
        # it starts, not on the whole backlog.
        "cursor": store.max_message_id(conn),
    }
    if args.json:
        print(json.dumps(out))
    else:
        who = f"@{out['handle']}" if out["handle"] else sid
        print(f"{who}  {C.DIM}({sid}){C.OFF}  cursor={out['cursor']}")
    return 0


def _wakes(conn, sid: str, m: dict) -> bool:
    """Whether this message may start a turn in an idle session by default.

    Only a question or a failure wakes; anything else is shown at the next turn (ATTN-7).

    Wakes: a DM the sender was allowed to send (same project, linked or granted
    project, shared chatroom, or a paired machine: the consent check is the
    opt-in); a role message; an urgent post in any room the session is in; a
    question (a ``?``) in the session's own project channel; and a post that
    names the session (``@handle`` or robot name). Any other post does not, and
    neither does a notice marked ``auto`` (a passed pipeline, a successful intent).
    The mod's token bucket still caps how often anything
    wakes it.
    """
    sender = m["from_session"]
    if m.get("auto"):
        return False  # a success or a hook's notice is history, not a request
    if sender == "daemon" and m["to_session"] == sid:
        done = store.intent_report_id(str(m["body"] or ""))
        if done is not None and store.intent_wait_covers(conn, sid, done):
            return False  # the agent's own `intent_wait` returns this outcome
    if m["to_session"] == sid:
        row = store.get_session(conn, sender)
        if row is not None and str(row["client"] or "").startswith(store.REMOTE_PREFIX):
            return True  # the pairing is the consent
        return store.consent_error(conn, sender, to_session=sid) is None
    if m["to_role"]:
        return True  # addressed to a role this session holds
    if m["urgent"]:
        return True
    if "?" in str(m["body"] or "") and _is_my_project_channel(conn, sid, str(m["topic"] or "")):
        return True  # a question to the project
    return _names_me(conn, sid, str(m["body"] or ""))


def _is_my_project_channel(conn, sid: str, topic: str) -> bool:
    """Whether ``topic`` is the ``proj:`` channel of this session's own project."""
    row = store.get_session(conn, sid)
    project = row["project_name"] if row is not None else None
    return bool(project) and topic == store.project_topic(project)


def _names_me(conn, sid: str, body: str) -> bool:
    """Whether ``body`` mentions this session as ``@handle`` or ``@robot-name``."""
    row = store.get_session(conn, sid)
    labels = [names.robot_name(sid)]
    if row is not None and row["handle"]:
        labels.append(str(row["handle"]))
    return any(
        re.search(rf"@{re.escape(n.lstrip('@'))}(?![\w-])", body, re.IGNORECASE) for n in labels
    )


DAEMON_PREVIEW_CHARS = 600


def _pull_row(m: dict, preview_chars: int, *, wakes: bool = False) -> dict:
    """The projection the mod gates on. Bodies are previewed, never shipped
    whole: the mod decides whether to wake, then the model reads full bodies
    through the `inbox` tool inside the drain turn.
    """
    body = m["body"]
    if m["from_session"] == "daemon":
        # The daemon's reports are short and in fixed forms: the mod puts a whole one in its
        # wake-up text, so a report must not arrive cut at the usual length.
        preview_chars = max(preview_chars, DAEMON_PREVIEW_CHARS)
    preview = body[:preview_chars]
    return {
        "id": m["id"],
        "from_session": m["from_session"],
        "from_display": m["from_display"],
        # Robot name is derived deterministically from the session id, so it is
        # spoof-resistant (unlike a self-assigned handle) — the mod gates its
        # push allow-list on this, not on from_display.
        "from_robot": names.robot_name(m["from_session"]),
        "from_human": m["from_session"] == HUMAN_SESSION,
        "wakes": wakes,
        "to_session": m["to_session"],
        "to_role": m["to_role"],
        "reply_to": m["reply_to"],
        "topic": m["topic"],
        "urgent": m["urgent"],
        "read": m["read"],
        "created_at": m["created_at"],
        "preview": preview,
        "truncated": len(body) > len(preview),
    }


def _resolve_me(conn, args) -> str | None:
    """`_me_session` with the uniform 'unknown --session' error for a CLI verb."""
    sid = _me_session(conn, args)
    if sid is None:
        print(f"no such session: {args.session!r}", file=sys.stderr)
    return sid


def cmd_pull(args) -> int:
    conn = store.connect()
    sid = _resolve_me(conn, args)
    if sid is None:
        return 1
    msgs = store.inbox_after(
        conn,
        sid,
        after_id=args.after,
        urgent_only=args.urgent_only,
        limit=args.limit,
    )
    cursor = msgs[-1]["id"] if msgs else args.after
    if args.json:
        print(
            json.dumps(
                {
                    "session_id": sid,
                    "cursor": cursor,
                    "messages": [
                        _pull_row(m, args.preview_chars, wakes=_wakes(conn, sid, m)) for m in msgs
                    ],
                }
            )
        )
    else:
        if not msgs:
            print(f"{C.DIM}nothing after #{args.after}{C.OFF}")
        for m in msgs:
            print(render(m, conn=conn), "\n")
    return 0


# How often `wait` re-resolves the acting session, so a /clear (new session id,
# same pid) is reported to the mod instead of leaving it on the retired inbox.
WAIT_REBIND_S = 30.0


def cmd_wait(args) -> int:
    """Block until the inbox has a row with ``id > --after``, then print it in
    `pull`'s JSON shape and exit (#37).

    One process per wake instead of one ``pull`` spawn per second. It watches
    ``PRAGMA data_version`` (a cheap per-connection counter that moves when any
    other connection commits) and queries only when it moves. It exits 0 with
    no messages at ``--timeout``, so the caller respawns with a fresh binary;
    exits 0 silently when its parent dies, so a killed client leaves no orphan;
    and prints ``{"rebound": true, "session_id", "cursor"}`` when the pid walk
    resolves to a different session than ``--session`` (a /clear).
    """
    conn = store.connect()
    sid = _resolve_me(conn, args)
    if sid is None:
        return 1
    from . import guard

    parent = os.getppid()
    start = time.monotonic()
    next_rebind = start + WAIT_REBIND_S
    seen: int | None = None
    msgs: list[dict] = []
    while True:
        version = conn.execute("PRAGMA data_version").fetchone()[0]
        if version != seen:
            seen = version
            msgs = store.inbox_after(
                conn, sid, after_id=args.after, urgent_only=args.urgent_only, limit=args.limit
            )
            if msgs:
                break
        now = time.monotonic()
        if os.getppid() != parent:
            return 0
        if args.session and now >= next_rebind:
            next_rebind = now + WAIT_REBIND_S
            actor = guard.resolve_actor(conn).session_id
            if actor not in (sid, HUMAN_SESSION) and store.get_session(conn, actor) is not None:
                out = {"rebound": True, "session_id": actor, "cursor": store.max_message_id(conn)}
                print(json.dumps(out), flush=True)
                return 0
        if now - start >= args.timeout:
            break
        time.sleep(args.interval)
    cursor = msgs[-1]["id"] if msgs else args.after
    rows = [_pull_row(m, args.preview_chars, wakes=_wakes(conn, sid, m)) for m in msgs]
    print(json.dumps({"session_id": sid, "cursor": cursor, "messages": rows}), flush=True)
    return 0


def cmd_send(args) -> int:
    body = " ".join(args.text).strip()
    if not body:
        print("nothing to send", file=sys.stderr)
        return 1
    if (args.to is None) == (args.topic is None):
        print("send needs exactly one of --to or --topic", file=sys.stderr)
        return 1
    conn = store.connect()
    sid = _resolve_me(conn, args)
    if sid is None:
        return 1
    row = store.get_session(conn, sid)
    to_session = None
    topic = None
    # a person's message wakes an ended session; an agent asks for it with --wake
    wake = args.wake or sid == HUMAN_SESSION
    if args.to:
        to_session = _resolve(conn, args.to)
        gone = store.ended_session(conn, args.to)
        if gone is not None and to_session in (None, gone["session_id"]):
            if not wake:
                print(store.ended_text(gone, args.to), file=sys.stderr)
                return 1
            to_session = str(gone["session_id"])
        if to_session is None:
            print(f"no agent matches '{args.to}' — try `agents`", file=sys.stderr)
            return 1
    else:
        topic = args.topic.lstrip("#")
        store.ensure_topic(conn, topic, created_by=sid)
    # Same cross-project consent + gated-topic gate the MCP `send` tool enforces
    # (issue #26): a session-identity CLI send must not be a back door.
    err = store.consent_error(conn, sid, to_session=to_session, topic=topic)
    if err is not None:
        print(err, file=sys.stderr)
        return 1
    mid = store.post_message(
        conn,
        from_session=sid,
        from_handle=row["handle"] if row else None,
        body=body,
        to_session=to_session,
        topic=topic,
        project=row["project"] if row else None,
        urgent=args.urgent,
    )
    dest = to_session or f"#{topic}"
    woken = None
    if (
        wake
        and to_session
        and store.session_has_process(conn, to_session) is False
        and config.wake_max_per_hour() > 0
    ):
        handle = row["handle"] if row else None
        project = row["project"] if row else None
        woken = store.request_wake(conn, sid, handle, project, to_session, mid)
    if args.json:
        out = {"id": mid, "from": sid, "to": dest, "urgent": bool(args.urgent)}
        print(json.dumps(out | ({"wake_intent_id": woken} if woken else {})))
    else:
        print(f"{C.GREEN}sent{C.OFF} #{mid} → {dest}")
    return 0


def cmd_mark_read(args) -> int:
    conn = store.connect()
    sid = _resolve_me(conn, args)
    if sid is None:
        return 1
    ids = None
    if args.ids:
        try:
            ids = [int(x) for x in args.ids.split(",") if x.strip()]
        except ValueError:
            print(f"--ids must be comma-separated integers: {args.ids!r}", file=sys.stderr)
            return 1
    n = store.mark_read(conn, sid, message_ids=ids, all_unread=args.all)
    if args.json:
        print(json.dumps({"marked": n}))
    else:
        print(f"marked {n}")
    return 0


WAKE_CAUSES = ("person", "pipeline", "intent", "daemon", "peer")


def _wake_cause(conn, sid: str, ids: str | None) -> str:
    """Why a turn was started for the messages ``ids`` (comma-separated); the first of
    ``WAKE_CAUSES`` that one of them has, or ``unknown``.
    """
    found = set()
    for part in (ids or "").split(","):
        m = store.get_message(conn, sid, int(part)) if part.strip().isdigit() else None
        if m is None:
            continue
        sender, body = m["from_session"], str(m["body"] or "")
        if sender == HUMAN_SESSION:
            found.add("person")
        elif sender != "daemon":
            found.add("peer")
        elif " pipeline " in body.split("\n", 1)[0]:
            found.add("pipeline")
        else:
            found.add("intent" if store.intent_report_id(body) is not None else "daemon")
    return next((c for c in WAKE_CAUSES if c in found), "unknown")


def cmd_wakes(args) -> int:
    """Print the turns cabildo started, per day and cause (REL-11)."""
    with closing(metrics.connect()) as meter:
        days = metrics.wakes_by_day(meter, time.time() - args.days * 86400)
    if args.json:
        print(json.dumps(days))
        return 0
    for day, causes in days.items():
        parts = "  ".join(f"{cause} {n}" for cause, n in causes.items())
        print(f"{day}  total {sum(causes.values())}  {parts}")
    if not days:
        print("no wakes recorded")
    return 0


def cmd_meter(args) -> int:
    """Record one push-triggered event in `hook_metrics` so `standup` can audit
    the cost of auto-turns ("turns triggered by push").
    """
    conn = store.connect()
    sid = _resolve_me(conn, args)
    if sid is None:
        return 1
    with closing(metrics.connect()) as meter:
        metrics.record(
            meter, session_id=sid, event=args.event, injected_chars=args.chars, elapsed_ms=None
        )
    if args.event in ("push_wake", "push_wake_retry", "cron_fire"):
        cause = "cron" if args.event == "cron_fire" else _wake_cause(conn, sid, args.ids)
        metrics.event("wake", cause, session_id=sid)
    if args.json:
        print(json.dumps({"ok": True, "event": args.event, "session": sid}))
    else:
        print(f"metered {args.event} for {sid}")
    return 0


def cmd_install(args) -> int:
    """Wire cabildo into the client(s): MCP server, hooks, and the push mod. Uses the
    venv this command runs from, so it works from a pip install; re-running is a no-op.
    """
    from . import install

    clients = {"both": ("claude", "codex"), "all": ("claude", "codex", "opencode")}.get(
        args.client, (args.client,)
    )
    return install.run(clients, print_only=args.print_only)


def cmd_plugin(args) -> int:
    """Install (or remove) the bundled Claude Code mod — push delivery, #30 —
    at user scope via `claude plugin`, the same steps `make install` runs. The
    MCP server and hooks give an agent cabildo inside a turn; this mod adds the
    doorbell that wakes an idle session when a message lands. Non-fatal: if
    `claude` is missing or the manifest fails to validate, it says so and the
    bus still works without it.
    """
    from . import mods

    def run(argv: list[str]) -> int:
        print(f"  {C.DIM}$ {' '.join(shlex.quote(c) for c in argv)}{C.OFF}")
        return subprocess.call(argv)

    if args.print_only:
        where = mods.mods_dir()
        print(f"{C.DIM}mod marketplace root:{C.OFF} {where or '(none found on this install)'}")
        print(f"{C.DIM}would run (scope {args.scope}):{C.OFF}")
        for argv in mods.plan(scope=args.scope, remove=args.remove):
            print(f"    $ {' '.join(shlex.quote(c) for c in argv)}")
        return 0

    verb = "remove" if args.remove else "install"
    print(f"{C.BOLD}{verb} {mods.PLUGIN_ID}{C.OFF} {C.DIM}(scope {args.scope}){C.OFF}")
    res = mods.remove(run, scope=args.scope) if args.remove else mods.install(run, scope=args.scope)
    if not res.ok:
        print(f"{C.YELLOW}skipped:{C.OFF} {res.reason} {C.DIM}(the bus still works){C.OFF}")
        return 1
    # A step that actually failed must not hide behind the green line; the
    # wording (single-sourced in mods) stays honest about the re-run case.
    for line in mods.step_warnings(res):
        print(f"  {C.YELLOW}!{C.OFF} {line}")
    if args.remove:
        print(f"{C.GREEN}removed{C.OFF} — restart Claude Code sessions to drop the doorbell")
    else:
        print(
            f"{C.GREEN}installed + enabled{C.OFF} — new sessions load it; restart a running "
            f"session to pick it up. It shells {C.BOLD}cabildo{C.OFF}, so set "
            f"{C.DIM}env.CABILDO_BIN{C.OFF} if cabildo is not on the session's PATH."
        )
    return 0


_LEVEL_COLOR = {"critical": C.RED, "warn": C.YELLOW, "info": C.CYAN}
# Robot codenames run long (quantum-cortana-ba22c); one column width for all of
# them beats every row wrapping differently.
_W = 22


def _parse_stop_time(s: str) -> float | None:
    """A wall-clock stop time (``23:00``, ``23``, ``11pm``, ``9:30pm``) as an
    epoch for today, rolled to tomorrow if it has already passed. None if it
    doesn't parse — the caller reports it rather than guessing a time.
    """
    raw = s.strip().lower().replace(" ", "")
    ampm = None
    if raw.endswith("am") or raw.endswith("pm"):
        ampm, raw = raw[-2:], raw[:-2]
    try:
        if ":" in raw:
            hh, mm = raw.split(":", 1)
            hour, minute = int(hh), int(mm)
        else:
            hour, minute = int(raw), 0
    except ValueError:
        return None
    if ampm == "pm" and hour < 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    # Naive local time: a fixed-offset aware datetime keeps today's UTC offset,
    # so "tomorrow 23:00" across a DST change would land an hour off.
    now = datetime.now()
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target.timestamp()


def cmd_stop(args) -> int:
    """Set the fleet's wind-down line: the time you mean to stop.

    ``cabildo stop 23:00`` tells every active session on this machine to wind
    down as 23:00 nears — a gentle nudge at ~45 min, firmer inside 15, and once
    past the line. Schedule-anchored, so it never fires in the afternoon; and
    advisory, so it never blocks a tool call. ``--project`` scopes the line to
    this repo instead of the whole fleet; ``--clear`` stands it down.
    """
    from .context import git_project

    conn = store.connect()
    scope = "global"
    if getattr(args, "project", False):
        try:
            path, _ = git_project(os.getcwd())
        except Exception:
            path = None
        if not path:
            print("--project: not inside a known project", file=sys.stderr)
            return 1
        scope = path

    if args.clear:
        n = store.clear_stops(conn, scope=None if args.all else scope)
        where = (
            "every scope" if args.all else ("this project" if scope != "global" else "the fleet")
        )
        print(f"stood down {n} stop line(s) for {where}" if n else "no active stop line to clear")
        return 0

    if not args.time:
        rows = store.active_stops(conn)
        if not rows:
            print(f"{C.DIM}no stop line set on {store.hostname()}{C.OFF}")
            return 0
        now = time.time()
        for r in rows:
            at = datetime.fromtimestamp(r["line_at"]).astimezone()
            dim = C.DIM
            delta = r["line_at"] - now
            when = f"in {_ago(delta)}" if delta > 0 else f"{_ago(-delta)} ago"
            label = "fleet" if r["scope"] == "global" else r["scope"]
            print(f"{C.BOLD}{at:%H:%M}{C.OFF} ({when}) · {label}")
            told = conn.execute(
                "SELECT COUNT(*) n FROM schedule_deliveries WHERE schedule_id=?", (r["id"],)
            ).fetchone()["n"]
            print(
                f"    {dim}set {_ago(now - r['created_at'])} ago · nudged {told} session(s){C.OFF}"
            )
        return 0

    line_at = _parse_stop_time(args.time)
    if line_at is None:
        print(f"could not read a time from {args.time!r} (try 23:00, 11pm, 23)", file=sys.stderr)
        return 1
    row = store.set_stop(conn, line_at=line_at, scope=scope, created_by=f"@{HUMAN_HANDLE}")
    at = datetime.fromtimestamp(row["line_at"]).astimezone()
    where = "this project" if scope != "global" else "every session on this machine"
    print(
        f"stop set for {C.BOLD}{at:%H:%M}{C.OFF} ({at:%a %d %b}) — {where} winds down "
        f"as it nears (nudge at ~45m, 15m, and past the line)"
    )
    print(f"{C.DIM}stand it down with: cabildo stop --clear{C.OFF}")
    return 0


def cmd_idle(args) -> int:
    """State of every Claude session on this machine: working, waiting, idle, or done.

    Shows a summary line, then one row per session that is not working, sorted by state.
    "Stoppable" means idle or done with no keeps (empty keeps = nothing blocking a stop).

    --stop [ID ...]: send SIGTERM to stoppable sessions. List IDs to stop specific ones;
    with no IDs, also pass --done to stop every stoppable session.
    """
    from . import activity
    from .workspace import sessions as wsessions

    conn = store.connect()
    live = store.active_sessions(conn)

    # Build a map from session_id to PID.
    sid_to_pid: dict[str, int] = {r["session_id"]: r["claude_pid"] for r in live if r["claude_pid"]}

    # Scan transcripts to find paths.
    all_sessions = wsessions.scan(None)
    sid_to_transcript: dict[str, Path] = {s.session_id: s.path for s in all_sessions}
    sid_to_tokens: dict[str, int] = {s.session_id: s.tokens.context for s in all_sessions}

    # Group into chains and find the ids for each head.
    rows = wsessions.build_rows(None)
    # For each row build a (session_id, pid, ids, transcript) tuple.
    items: list[tuple[str, int, tuple[str, ...], Path, int]] = []
    for row in rows:
        head = row.head
        pid = None
        for sid in reversed(row.ids):
            if sid in sid_to_pid:
                pid = sid_to_pid[sid]
                break
        if pid is None:
            continue
        transcript = sid_to_transcript.get(head.session_id, head.path)
        context_tokens = sid_to_tokens.get(head.session_id, 0)
        items.append((head.session_id, pid, row.ids, transcript, context_tokens))

    activities = [
        activity.measure(sid, pid, ids, transcript, ctx) for sid, pid, ids, transcript, ctx in items
    ]

    stoppable_list = activity.stoppable(activities)
    total_rss = sum(a.rss_mb for a in activities)
    stoppable_rss = sum(a.rss_mb for a in stoppable_list)

    # Counts per state.
    state_counts: dict[str, int] = {}
    for a in activities:
        state_counts[a.state] = state_counts.get(a.state, 0) + 1

    total = len(activities)
    print(
        f"working {state_counts.get('working', 0)}"
        f"  waiting {state_counts.get('waiting', 0)}"
        f"  idle {state_counts.get('idle', 0)}"
        f"  done {state_counts.get('done', 0)}"
        f"   {total} Claude{'s' if total != 1 else ''}, {total_rss / 1024:.1f} GB"
    )

    # Print table of non-working sessions.
    non_working = [a for a in activities if a.state != "working"]
    # Sort: waiting first, then idle, then done.
    _order = {"waiting": 0, "idle": 1, "done": 2, "working": 3}
    non_working.sort(key=lambda a: (_order.get(a.state, 9), -(time.time() - a.since)))

    if non_working:
        print(f"\n{'STATE':<8} {'FOR':<6} {'CONTEXT':<8} {'KEEPS':<12} LABEL")
        now = time.time()
        for a in non_working:
            age_secs = now - a.since
            if age_secs >= 86400:
                age = f"{age_secs / 86400:.0f}d"
            elif age_secs >= 3600:
                age = f"{age_secs / 3600:.0f}h"
            elif age_secs >= 60:
                age = f"{age_secs / 60:.0f}m"
            else:
                age = f"{age_secs:.0f}s"
            ctx = f"{a.context_tokens // 1000}k" if a.context_tokens else "-"
            keeps = ",".join(a.keeps) if a.keeps else "-"
            # Label: use session id for now (Stage 2 adds labels).
            label = a.session_id[:8]
            print(f"{a.state:<8} {age:<6} {ctx:<8} {keeps:<12} {label}")

    if stoppable_list:
        print(f"\nstoppable: {len(stoppable_list)} ({stoppable_rss / 1024:.1f} GB)")
    else:
        print("\nstoppable: 0")

    stop_ids: list[str] | None = getattr(args, "stop", None)
    stop_done: bool = getattr(args, "done", False)

    if stop_ids is None:
        return 0  # --stop not given; display-only run

    if stop_ids:
        # Stop specific sessions by ID prefix or full ID.
        to_stop = [
            a for a in stoppable_list if any(a.session_id.startswith(prefix) for prefix in stop_ids)
        ]
    elif stop_done:
        to_stop = list(stoppable_list)
    else:
        print("error: --stop with no IDs requires --done to stop every stoppable session")
        return 1

    if not to_stop:
        print("no matching stoppable sessions")
        return 0

    from . import ending

    stopped = 0
    for a in to_stop:
        try:
            ended = ending.ask(conn, a.session_id)
            print(f"stopping {a.session_id[:8]} (pid {ended.pid}, via {ended.how})")
            stopped += 1
        except ending.Refused as exc:
            print(f"skipped {a.session_id[:8]}: {exc}")

    print(f"\nstopped: {stopped}")
    return 0


def cmd_peers(args) -> int:
    """Sessions on the bus: state, last seen, role, and name.

    Default: sessions active in the last 30 minutes.
    --all: include sessions active in the last 24 hours.
    """
    window = 86400.0 if args.all else None
    with store.connect() as conn:
        rows = store.active_sessions(conn, window=window)
    if not rows:
        print("no sessions")
        return 0
    now = time.time()
    print(f"{'STATE':<8} {'SEEN':<6} {'ROLE':<20} SESSION")
    for r in rows:
        state = store.presence_state(r)
        seen_secs = now - r["last_seen_at"]
        if seen_secs >= 86400:
            seen = f"{seen_secs / 86400:.0f}d"
        elif seen_secs >= 3600:
            seen = f"{seen_secs / 3600:.0f}h"
        elif seen_secs >= 60:
            seen = f"{seen_secs / 60:.0f}m"
        else:
            seen = f"{seen_secs:.0f}s"
        role = (r["role"] or "")[:20]
        name = store.display_name(r)
        print(f"{state:<8} {seen:<6} {role:<20} {name} ({r['session_id'][:8]})")
    return 0


def cmd_mem(args) -> int:
    """This machine's memory, attributed to agents.

    The point of the attribution is that `top` cannot do it: it shows you a
    7 GB python and leaves you to work out whose it is and whether anyone is
    still waiting for it.
    """
    from . import monitor, procs

    conn = store.connect()
    live = store.active_sessions(conn)
    pid_to_session = {r["claude_pid"]: r["session_id"] for r in live if r["claude_pid"]}
    live_ids = {r["session_id"] for r in live}
    snap = procs.snapshot(min_rss_mb=args.min_mb, pid_to_session=pid_to_session)
    loose = [p for p in procs.loose(snap, live_ids) if not procs.is_self(p)]

    def who_of(p) -> str:
        """Plain text, no escapes: these get %-padded into columns, and ANSI
        inside a padded field misaligns every row that uses it.
        """
        if p.session_id:
            return store.display_name(store.get_session(conn, p.session_id), p.session_id)
        return f"claude {p.claude_pid}" if p.claude_pid else "—"

    if not args.loose:
        m = snap.memory
        th = monitor.Thresholds()
        level = monitor.level_for(snap, th)
        col = _LEVEL_COLOR.get(level or "", C.GREEN)
        print(
            f"{col}{C.BOLD}{m.avail_pct:.0f}% available{C.OFF} "
            f"({m.available_kb / 1048576:.1f}G of {m.total_kb / 1048576:.1f}G)"
            + (
                f" · swap {m.swap_used_pct:.0f}% of {m.swap_total_kb / 1048576:.0f}G"
                if m.swap_total_kb
                else ""
            )
            + (
                f" · stalled {snap.stall_pct:.1f}% of the last minute"
                if snap.pressure
                else f" {C.DIM}· no PSI ({'Linux-only' if sys.platform != 'linux' else 'not in this kernel'}){C.OFF}"
            )
            + (f" → {col}{level}{C.OFF}" if level else "")
        )

        by_session = snap.by_session()
        if by_session:
            ranked = sorted(by_session.items(), key=lambda kv: -sum(p.rss_kb for p in kv[1]))
            agents_kb = sum(p.rss_kb for p in snap.procs if p.session_id)
            print(
                f"\n{C.BOLD}by agent{C.OFF} {C.DIM}— {len(ranked)} agent(s) holding "
                f"{agents_kb / 1048576:.1f}G of the {sum(p.rss_kb for p in snap.procs) / 1048576:.1f}G "
                f"in processes over {args.min_mb}M{C.OFF}"
            )
            for sid, plist in ranked[: args.top]:
                total = sum(p.rss_kb for p in plist) / 1048576.0
                row = store.get_session(conn, sid)
                name = store.display_name(row, sid)
                state = "" if row and row["status"] == "active" else f" {C.RED}(gone){C.OFF}"
                print(
                    f"  {_sender_color(name)}{name:<{_W}}{C.OFF} {total:5.1f}G  "
                    f"{len(plist)} proc(s){state}"
                )
                for p in sorted(plist, key=lambda p: -p.rss_kb)[:3]:
                    print(f"      {C.DIM}pid {p.pid:<8} {p.rss_mb:>5}M  {p.label(70)}{C.OFF}")
            if len(ranked) > args.top:
                rest = sum(p.rss_kb for _, pl in ranked[args.top :] for p in pl)
                print(
                    f"  {C.DIM}… and {len(ranked) - args.top} more, "
                    f"{rest / 1048576:.1f}G between them{C.OFF}"
                )

        print(f"\n{C.BOLD}biggest processes{C.OFF}")
        for p in snap.procs[: args.top]:
            print(f"  {p.rss_mb:>6}M  {who_of(p):<{_W}} {C.DIM}{p.label(64)}{C.OFF}")

    if loose:
        total = sum(p.rss_kb for p in loose) / 1048576.0
        print(
            f"\n{C.RED}{C.BOLD}left behind{C.OFF} — {len(loose)} process(es), "
            f"{total:.1f}G, owned by agents that are gone"
        )
        now = time.time()
        for p in sorted(loose, key=lambda p: -p.rss_kb):
            age = _ago(now - p.started_at) if p.started_at else "?"
            print(
                f"  {p.rss_mb:>6}M  pid {p.pid:<8} {C.DIM}{age:>4} old  "
                f"{who_of(p):<{_W}} {p.label(52)}{C.OFF}"
            )
        print(
            f"{C.DIM}nothing here is killed for you. `kill {loose[0].pid}` etc., "
            f"once you recognize them.{C.OFF}"
        )
    elif args.loose:
        print(f"{C.DIM}nothing left behind{C.OFF}")
    return 0


def cmd_code(args) -> int:
    """Chat with the local-model coding agent, or run one task with `cabildo code "task"`.

    The agent is a bus client: it registers a session (client ``local``), claims each file
    before it edits it, and releases the claims when it exits. Text streams as the model
    writes it, each tool call is shown, Ctrl-C stops the current turn, Ctrl-D exits.
    """
    import contextlib
    import uuid
    from functools import partial
    from pathlib import Path

    from .agent.claims import BusClaims
    from .agent.client import chat_stream
    from .agent.instructions import with_instructions
    from .agent.loop import SYSTEM, run
    from .agent.tools import TOOLS
    from .agent.types import Context, Endpoint, Message, ToolCall

    tools = TOOLS
    if args.escalate:
        import os

        from .agent.escalate import Escalator, anthropic_ask

        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            print("--escalate needs ANTHROPIC_API_KEY (each escalation is billed to it)")
            return 1
        tools = (
            *TOOLS,
            Escalator(anthropic_ask(args.escalate, key), limit=args.max_escalations).tool(),
        )
    cwd = Path.cwd()
    claims = BusClaims(cwd, session_id=f"local-{uuid.uuid4().hex[:8]}")
    system, agents_md = with_instructions(SYSTEM, cwd, Path(claims.root))
    endpoint = Endpoint(base_url=args.base_url, model=args.model)
    ctx = Context(cwd=cwd, claims=claims)

    def write(piece: str) -> None:
        sys.stdout.write(piece)
        sys.stdout.flush()

    def show_tool(call: ToolCall, result: str) -> None:
        shown = ", ".join(f"{k}={str(v)[:60]!r}" for k, v in call.args.items())
        first = (result.splitlines() or [""])[0][:100]
        write(f"\n{C.DIM}● {call.name}({shown}) → {first}{C.OFF}\n")

    def turn(line: str, history: tuple[Message, ...]) -> tuple[Message, ...]:
        try:
            out = run(
                line,
                endpoint=endpoint,
                tools=tools,
                ctx=ctx,
                history=history,
                system=system,
                on_tool=show_tool,
                ask=partial(chat_stream, on_text=write),
            )
        except KeyboardInterrupt:
            write(f"\n{C.DIM}(interrupted){C.OFF}\n")
            return history
        except OSError as exc:
            write(f"\n{C.RED}cannot reach {endpoint.base_url}: {exc}{C.OFF}\n")
            return history
        write("\n")
        return out

    try:
        if args.task:
            turn(args.task, ())
            return 0
        with contextlib.suppress(ImportError):
            import readline  # noqa: F401  (importing it gives input() line editing and history)
        print(
            f"{C.BOLD}cabildo code{C.OFF} {C.DIM}{endpoint.model} @ {endpoint.base_url} · {cwd}\n"
            f"{agents_md.name + ' loaded · ' if agents_md else ''}"
            f"/clear forgets the conversation · /exit or Ctrl-D leaves{C.OFF}"
        )
        history: tuple[Message, ...] = ()
        while True:
            try:
                line = input(f"\n{C.GREEN}>{C.OFF} ").strip()
            except EOFError:
                print()
                break
            except KeyboardInterrupt:
                print(f"{C.DIM}(Ctrl-D to leave){C.OFF}")
                continue
            if line in {"/exit", "/quit"}:
                break
            if line == "/clear":
                history = ()
                print(f"{C.DIM}conversation cleared{C.OFF}")
                continue
            if line:
                history = turn(line, history)
    finally:
        claims.release_all()
    return 0


def cmd_load(args) -> int:
    """CPU, heat and power of this machine, with CPU time attributed to agents.

    A short powertop for the fleet: one screen of numbers, then who uses the CPU.
    Every panel is optional. A panel is skipped when this machine has no source for it.
    """
    from . import machine, monitor, procs

    conn = store.connect()
    live = store.active_sessions(conn)
    pid_to_session = {r["claude_pid"]: r["session_id"] for r in live if r["claude_pid"]}

    sampler = machine.Sampler()
    sampler.sample()
    time.sleep(args.window)
    s = sampler.sample()
    c = s.cpu
    th = monitor.Thresholds()

    level = monitor.cpu_level(c, th)
    col = _LEVEL_COLOR.get(level or "", C.GREEN)
    busy = f"{s.busy_pct:.0f}% busy" if s.busy_pct is not None else "busy: n/a"
    stall = (
        f"stalled {c.stall_pct:.1f}% of the last minute"
        if c.stall_pct is not None
        else f"{C.DIM}no CPU PSI{C.OFF}"
    )
    print(
        f"{col}{C.BOLD}CPU {busy}{C.OFF} · load {c.load1:.1f} / {c.load5:.1f} / {c.load15:.1f} "
        f"on {c.cores} cores · {stall}" + (f" → {col}{level}{C.OFF}" if level else "")
    )
    hw = []
    if c.freq_mhz:
        max_part = f" of {c.max_mhz / 1000:.1f}" if c.max_mhz else ""
        hw.append(f"{c.freq_mhz / 1000:.1f}{max_part} GHz")
    if c.governor:
        hw.append(c.governor)
    if c.temp_c is not None:
        hw.append(f"{c.temp_c:.0f}°C")
    if s.throttle_events:
        hw.append(f"{C.RED}{s.throttle_events} throttle event(s){C.OFF}")
    if hw:
        print(f"  {' · '.join(hw)}")

    m = procs.memory()
    if m.ok:
        print(
            f"RAM {m.avail_pct:.0f}% available ({m.available_kb / 1048576:.1f}G of "
            f"{m.total_kb / 1048576:.1f}G)"
        )

    power = []
    if s.battery:
        b = s.battery
        part = f"battery {b.pct:.0f}% {b.status.lower()}"
        if b.watts:
            part += f" at {b.watts:.1f} W"
        if b.hours_left is not None:
            part += f", about {int(b.hours_left)}h {int((b.hours_left % 1) * 60):02d}m left"
        power.append(part)
    if s.package_watts is not None:
        power.append(f"CPU package {s.package_watts:.1f} W")
    if power:
        print("power: " + " · ".join(power))
    else:
        print(
            f"{C.DIM}power: no readable source (no battery, and RAPL is root-only or absent){C.OFF}"
        )

    if not s.hogs:
        print(f"\n{C.DIM}no process above {machine.HOG_MIN_PCT:.0f}% of a core{C.OFF}")
        return 0
    procs.attribute(list(s.hogs), pid_to_session=pid_to_session)
    by_session: dict[str, list] = {}
    for p in s.hogs:
        if p.session_id:
            by_session.setdefault(p.session_id, []).append(p)
    if by_session:
        ranked = sorted(by_session.items(), key=lambda kv: -sum(p.cpu_pct for p in kv[1]))
        print(f"\n{C.BOLD}by agent{C.OFF} {C.DIM}(cores in use over {args.window:g}s){C.OFF}")
        for sid, plist in ranked[: args.top]:
            name = store.display_name(store.get_session(conn, sid), sid)
            cores = sum(p.cpu_pct for p in plist) / 100.0
            print(
                f"  {_sender_color(name)}{name:<{_W}}{C.OFF} {cores:5.1f} cores  "
                f"{len(plist)} proc(s)"
            )
    print(f"\n{C.BOLD}busiest processes{C.OFF}")
    for p in s.hogs[: args.top]:
        who = (
            store.display_name(store.get_session(conn, p.session_id), p.session_id)
            if p.session_id
            else (f"claude {p.claude_pid}" if p.claude_pid else "—")
        )
        print(f"  {p.cpu_pct:>5.0f}%  {who:<{_W}} {C.DIM}{p.label(64)}{C.OFF}")
    return 0


def _ago(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h"
    return f"{s // 86400}d"


def _session_state(row, now: float) -> tuple[str, str, str]:
    """(icon, color, label) for a transcript's cabildo status. A transcript with
    no bus row is an older/untracked session — still resumable, just unlabelled
    by cabildo. `active` + recently seen is live; `active` + stale is idle
    (its claude is likely gone but no SessionEnd/reap fired yet); anything the
    bus closed reads as ended.
    """
    if row is None:
        return ("○", C.DIM, "no bus record")
    if row["status"] == "active" and (now - row["last_seen_at"]) <= store.ACTIVE_WINDOW:
        return ("●", C.GREEN, "live")
    if row["status"] == "active":
        return ("◐", C.YELLOW, "idle")
    return ("✓", C.DIM, "ended")


def cmd_sessions(args) -> int:
    """The recovery board: every Claude session in this project, newest first,
    each with the title you gave it (your first message), where you left off
    (your last), and the exact command to resume it. Joins Claude Code's own
    transcripts against cabildo's live/ended status so you can tell a running
    tab from one your laptop took down.
    """
    from . import transcript
    from .context import git_project

    conn = store.connect()
    if args.all:
        slug = None
        scope = "all projects"
    else:
        root, name = git_project(os.getcwd())
        slug = transcript.project_slug(root)
        scope = name
    digs = transcript.list_sessions(slug=slug)
    if args.limit:
        digs = digs[: args.limit]
    if not digs:
        print(f"{C.DIM}no transcripts found for {scope}{C.OFF}")
        return 0

    now = time.time()
    print(
        f"{C.DIM}sessions for {C.OFF}{C.BOLD}{scope}{C.OFF}{C.DIM} — newest first. "
        f"resume any with `claude --resume <id>`.{C.OFF}\n"
    )
    for d in digs:
        sid = d["session_id"]
        row = store.get_session(conn, sid)
        name = store.display_name(row, sid)
        icon, col, state = _session_state(row, now)
        turns = d["turns"]
        plural = "s" if turns != 1 else ""
        namecol = _sender_color(name)
        print(
            f"  {col}{icon}{C.OFF} {namecol}{C.BOLD}{name:<24}{C.OFF} "
            f"{C.DIM}{_ago(now - d['mtime']):>4} ago · {turns} turn{plural} · {state}{C.OFF}"
        )
        print(f"      {d['title'][:100]}")
        last = (d.get("last") or "").strip()
        if last and last != d["title"]:
            print(f"      {C.DIM}↳ left off: {last[:88]}{C.OFF}")
        print(f"      {C.DIM}claude --resume {sid}{C.OFF}")
    return 0


def _fmt_tokens(chars: int) -> str:
    from .transcript import CHARS_PER_TOKEN

    return f"{chars // CHARS_PER_TOKEN:,} tok"


def _print_role_tools() -> None:
    """The ``cabildo cost`` section on tools that roles offer: calls, tokens and dollars of the
    last day and the last 7 days. The gateway counts the same tokens, so this is a breakdown of
    its total and not an addition to it.
    """
    now = time.time()
    with closing(store.connect()) as conn:
        rows = conn.execute(
            "SELECT role, tool, "
            "SUM(at >= ?1) AS day_calls, SUM(CASE WHEN at >= ?1 THEN COALESCE(usd,0) END) AS day_usd, "
            "COUNT(*) AS week_calls, SUM(input_tokens + output_tokens) AS tokens, "
            "SUM(COALESCE(usd,0)) AS week_usd, SUM(status='failed') AS failed "
            "FROM tool_requests WHERE at >= ?2 AND status<>'refused' GROUP BY role, tool "
            "ORDER BY week_usd DESC, week_calls DESC",
            (now - 86400, now - 7 * 86400),
        ).fetchall()
    if not rows:
        return
    print(f"\n{C.BOLD}Role tools{C.OFF} {C.DIM}(a breakdown of the gateway's tokens){C.OFF}")
    print(
        f"   {'tool':<28}{'24 h':>6}{'$ 24 h':>9}{'7 d':>6}{'$ 7 d':>9}{'tokens':>10}{'failed':>8}"
    )
    for r in rows:
        print(
            f"   {r['role'] + '.' + r['tool']:<28}{r['day_calls'] or 0:>6}"
            f"{r['day_usd'] or 0:>9.3f}{r['week_calls']:>6}{r['week_usd']:>9.3f}"
            f"{r['tokens'] or 0:>10,}{r['failed'] or 0:>8}"
        )


def _print_tool_calls(since: float | None) -> None:
    """The ``cabildo cost`` section on MCP tools: calls, errors and time per tool, and the tools
    nobody called. The record starts when the first call was stored, so a short record says so.
    """
    from . import mcp_server

    with closing(metrics.connect()) as meter:
        found = metrics.tool_summary(meter, since or 0.0)
        began = metrics.tools_recorded_since(meter)
    print(f"\n{C.BOLD}MCP tool calls{C.OFF} {C.DIM}(every call is recorded, no arguments){C.OFF}")
    if not found or began is None:
        print(f"   {C.DIM}none recorded yet{C.OFF}")
        return
    print(f"   {C.DIM}recording since {datetime.fromtimestamp(began):%Y-%m-%d %H:%M}{C.OFF}")
    print(f"   {'tool':<28}{'calls':>8}{'errors':>8}{'p95 ms':>9}")
    for e in found[:15]:
        print(f"   {e['tool']:<28}{e['calls']:>8,}{e['errors']:>8,}{e['p95_ms']:>9.1f}")
    if len(found) > 15:
        print(f"   {C.DIM}... and {len(found) - 15} more tools called{C.OFF}")
    called = {e["tool"] for e in found}
    idle = sorted(t for t in mcp_server.mcp._tools if t not in called)
    if idle:
        shown = ", ".join(idle[:20]) + (f" ... (+{len(idle) - 20})" if len(idle) > 20 else "")
        print(
            f"   {C.DIM}never called ({len(idle)} of {len(mcp_server.mcp._tools)}): {shown}{C.OFF}"
        )


def cmd_cost(args) -> int:
    """What running cabildo costs: context it injects (hook_metrics), the hook
    latency per tool call, and the tokens agents spend calling its tools
    (scanned from Claude Code transcripts).
    """
    from . import transcript
    from .transcript import CHARS_PER_TOKEN

    since = time.time() - args.days * 86400 if args.days else None
    window = f"last {args.days}d" if args.days else "all time"

    # --- 1 & 2: passive overhead cabildo pushes into sessions + hook latency ---
    with closing(metrics.connect()) as meter:
        m = metrics.summary(meter, since=since, session_id=args.session)
    t = m["total"]
    print(
        f"{C.BOLD}cabildo cost · {window}"
        f"{' · session ' + args.session[:8] if args.session else ''}{C.OFF}\n"
    )

    print(
        f"{C.BOLD}1. Context injected by hooks{C.OFF} "
        f"{C.DIM}(banners, unread lines — billed every turn while in context){C.OFF}"
    )
    if t["fires"]:
        print(
            f"   {t['chars']:,} chars ≈ {_fmt_tokens(t['chars'])} "
            f"over {t['fires']:,} hook fires, {t['sessions']} session(s)"
        )
        print(
            f"\n{C.BOLD}2. Hook latency{C.OFF} "
            f"{C.DIM}(a subprocess per hook fire; the recurring cost when quiet){C.OFF}"
        )
        print(
            f"   {'event':<16}{'fires':>8}{'injected':>12}{'chars':>10}{'avg ms':>9}"
            f"{'p95 ms':>9}{'total s':>10}"
        )
        for e in m["per_event"]:
            print(
                f"   {e['event']:<16}{e['fires']:>8,}{e['injections']:>12,}"
                f"{e['chars']:>10,}{(e['avg_ms'] or 0):>9.1f}{(e['p95_ms'] or 0):>9.1f}"
                f"{(e['total_ms'] or 0) / 1000:>10.1f}"
            )
    else:
        print(
            f"   {C.DIM}no hook_metrics yet — the instrumented hooks must be "
            f"installed & a session run before data appears.{C.OFF}"
        )

    # --- 4 (printed here, before the slow transcript scan): what was refused or failed ---
    with closing(metrics.connect()) as meter:
        found = metrics.events_summary(meter, since or 0.0)
        failures = metrics.events_by_day(meter, metrics.HOOK_ERROR, since or 0.0)
    print(
        f"\n{C.BOLD}Guard denials and hook failures{C.OFF} "
        f"{C.DIM}(kept {metrics.RETENTION_DAYS} days){C.OFF}"
    )
    if found:
        print(f"   {'kind':<13}{'name':<18}{'count':>7}{'sessions':>10}")
        for e in found:
            print(f"   {e['kind']:<13}{e['name']:<18}{e['n']:>7,}{e['sessions']:>10}")
        if failures:
            days = ", ".join(f"{d} {n}" for d, n in failures.items())
            print(f"   {C.DIM}hook failures per day: {days}{C.OFF}")
    else:
        print(f"   {C.DIM}none recorded in this window{C.OFF}")

    with closing(store.connect()) as bus:
        times = store.push_step_times(bus, since or 0.0)
    print(
        f"\n{C.BOLD}Push steps{C.OFF} {C.DIM}(seconds, pushes that finished in the window){C.OFF}"
    )
    if times:
        print(f"   {'step':<14}{'runs':>6}{'median':>9}{'p95':>9}{'max':>9}")
        for step, secs in sorted(times.items(), key=lambda kv: -sum(kv[1])):
            ordered = sorted(secs)
            median = ordered[len(ordered) // 2]
            p95 = ordered[int((len(ordered) - 1) * 0.95)]
            print(f"   {step:<14}{len(ordered):>6}{median:>9.1f}{p95:>9.1f}{ordered[-1]:>9.1f}")
    else:
        print(f"   {C.DIM}no push with step times yet{C.OFF}")

    _print_tool_calls(since)
    _print_role_tools()

    # --- 3: tokens agents spend calling cabildo tools (from transcripts) ---
    print(
        f"\n{C.BOLD}3. Agent tool traffic{C.OFF} "
        f"{C.DIM}(cabildo tool calls + results, scanned from transcripts — approx){C.OFF}"
    )
    tr = transcript.scan(session_id=args.session)
    if tr["calls"]:
        print(
            f"   {tr['calls']:,} calls across {tr['files']} transcript(s): "
            f"{tr['input_chars']:,} in + {tr['output_chars']:,} out chars "
            f"≈ {tr['tokens_est']:,} tok"
        )
        print(f"\n   {'tool':<28}{'calls':>8}{'in tok':>10}{'out tok':>10}")
        for name, e in sorted(
            tr["by_tool"].items(), key=lambda kv: -(kv[1]["input_chars"] + kv[1]["output_chars"])
        ):
            short = name.replace("mcp__cabildo__", "")
            print(
                f"   {short:<28}{e['calls']:>8,}"
                f"{e['input_chars'] // CHARS_PER_TOKEN:>10,}"
                f"{e['output_chars'] // CHARS_PER_TOKEN:>10,}"
            )
    else:
        print(f"   {C.DIM}no cabildo tool calls found in transcripts.{C.OFF}")

    if args.rate:
        total_tok = t["chars"] // CHARS_PER_TOKEN + tr["tokens_est"]
        print(
            f"\n{C.BOLD}≈ €{total_tok / 1_000_000 * args.rate:.4f}{C.OFF} "
            f"{C.DIM}at €{args.rate}/1M tok (rough; ignores prompt caching, "
            f"which makes re-sent context much cheaper){C.OFF}"
        )
    else:
        print(
            f"\n{C.DIM}Pass --rate <€ per 1M tokens> for a € estimate. Caveat: "
            f"prompt caching makes re-sent context far cheaper than raw tokens.{C.OFF}"
        )
    return 0


def _cmd_browser_extension(args) -> int:
    """``cabildo browser extension``: the extension that opens your browser to agents."""
    if args.extension_cmd == "host":
        from .browser import chrome_host

        flavor = chrome_host.FIREFOX if args.firefox else chrome_host.CHROME
        return chrome_host.run(flavor=flavor)
    from .browser import chrome_install, firefox_install

    if args.extension_cmd == "status":
        print("\n".join([*chrome_install.status(), *firefox_install.status()]))
        return 0
    profiles = chrome_install.profile_dirs()
    firefox = firefox_install.manifest_dir()
    if not profiles and firefox is None:
        print(
            "cabildo browser extension: no Chrome, Chromium or Firefox profile found",
            file=sys.stderr,
        )
        return 1
    if profiles:
        _install_chrome(chrome_install.install(profiles))
    if firefox is not None:
        _install_firefox(firefox_install.install(firefox))
    return 0


def _serve_command(browser: str) -> str:
    """The command that gives agents the tools of the person's ``browser``."""
    from . import mcp_config

    serve = [*mcp_config._command("cabildo", "cabildo.cli"), "browser", "serve", f"--{browser}"]
    return f"claude mcp add --scope user cabildo-{browser} -- {shlex.join(serve)}"


def _install_chrome(done) -> None:
    for path in done.manifests:
        print(f"wrote {path}")
    print(
        "\nIn Chrome, once, add the extension from the Chrome Web Store:\n"
        "  https://chromewebstore.google.com/detail/cabildo/hejanomgpadlklndbdpialjmdabpboel\n"
        "or load this copy: open chrome://extensions, turn on Developer mode, Load unpacked:\n"
        f"  {done.extension}\n"
        "Then give agents the tools:\n"
        f"  {_serve_command('chrome')}\n"
    )


def _install_firefox(done) -> None:
    for path in done.manifests:
        print(f"wrote {path}")
    print(
        "\nIn Firefox, open about:debugging#/runtime/this-firefox, press Load Temporary\n"
        f"Add-on and pick {done.extension / 'manifest.json'}\n"
        "Firefox removes it when it closes: load it again after a restart.\n"
        "Then give agents the tools:\n"
        f"  {_serve_command('firefox')}"
    )


def cmd_browser(args) -> int:
    """``cabildo browser``: status, reap, doctor of the browser agents use."""
    if args.browser_cmd == "extension":
        return _cmd_browser_extension(args)
    if args.browser_cmd == "sizes":
        from .browser.sizes import GROUPS

        for group, presets in GROUPS.items():
            print(f"\n{group}:")
            for s in presets:
                print(f"  {s.name:<22} {s.width}x{s.height:<6}  {s.text}")
        print()
        return 0
    if args.browser_cmd == "serve":
        from .browser import server as browser_server
        from .browser.sizes import parse as parse_size

        if args.headless or args.user_data_dir:
            print(
                "cabildo browser serve: the browser is always visible and isolated, "
                "so --headless and --user-data-dir are refused",
                file=sys.stderr,
            )
            return 2
        size = parse_size("default")
        if getattr(args, "size", ""):
            try:
                size = parse_size(args.size)
            except ValueError as exc:
                print(f"cabildo browser serve: {exc}", file=sys.stderr)
                return 2
        return browser_server.serve(
            browser_server.Session(
                channel=args.browser or args.channel,
                own=args.own,
                size=size,
                storage_state=(
                    Path(args.storage_state).expanduser()
                    if args.storage_state and not args.own
                    else None
                ),
                output_dir=(
                    Path(args.output_dir).expanduser()
                    if args.output_dir
                    else browser_server.Session().output_dir
                ),
            )
        )

    from . import procs
    from .browser import entry as browser_entry
    from .browser import fleet as browser_fleet
    from .browser import report as browser_report

    try:
        entry = browser_entry.load_entry()
    except ValueError as exc:
        print(f"cabildo browser: {exc}", file=sys.stderr)
        return 1
    saved = getattr(args, "storage_state", None) or (entry.flags.storage_state if entry else None)
    state = browser_entry.read_storage_state(
        Path(saved).expanduser() if saved else browser_entry.DEFAULT_STATE
    )

    if args.browser_cmd == "login":
        from .browser import login as browser_login

        saved = browser_login.run(
            Path(args.profile).expanduser() if args.profile else browser_login.default_profile(),
            state.path,
            channel=args.channel,
            say=print,
        )
        if saved is None:
            return 1
        print(f"saved {saved.cookies} cookies, {saved.origins} origins to {saved.path} (mode 600)")
        print("Agent browsers pick it up on their next tool call.")
        return 0

    if args.browser_cmd == "doctor":
        findings = browser_entry.check(entry, state)
        print("\n".join(browser_report.doctor(findings)))
        return 1 if any(f.level == "fail" for f in findings) else 0

    processes = procs.processes()
    fleet = browser_fleet.find(processes)
    if args.browser_cmd == "status":
        print("\n".join(browser_report.status(fleet, state, now=time.time())))
        return 0

    protect = browser_fleet.ancestors(os.getpid(), processes)
    targets = browser_fleet.pick(
        fleet, everything=args.all, include_mine=args.include_mine, protect=protect
    )
    if args.dry_run:
        print("\n".join(browser_report.reap_plan(targets)))
        return 0
    print("\n".join(browser_report.reap_result(browser_fleet.stop(targets))))
    return 0


def _age(secs: float) -> str:
    s = int(secs)
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    return f"{s // 86400}d"


def _branch_line_stats(e: dict) -> str:
    """The shared middle columns for a worktree or a bare branch: ahead/behind and
    whether it is already contained in the trunk.
    """
    ab = "?" if e["ahead"] is None else f"+{e['ahead']} -{e['behind']}"
    trunk = f" {C.DIM}in-trunk{C.OFF}" if e.get("in_trunk") else ""
    return f"{ab:>9}{trunk}"


def _agent_label(agent: dict | None) -> str:
    if not agent:
        return f"{C.DIM}no agent{C.OFF}"
    state = agent.get("presence") or agent.get("status") or ""
    col = C.GREEN if state in ("working", "registered") else C.DIM
    return f"{col}{agent['name']}{C.OFF} {C.DIM}({state}){C.OFF}"


def cmd_wan(_args) -> int:
    """Print the WAN peers the daemon syncs with, and their last pull."""
    from . import wan

    report = wan.peers_report()
    if not report:
        print(
            f"{C.DIM}no WAN peers: set [project.<name>.remote] in {store.home()}/config.toml, "
            f"then restart the daemon{C.OFF}"
        )
        return 0
    for r in report:
        last = r["last_pull"]
        state = "not pulled yet" if last is None else last["error"] or f"cursor {last['cursor']}"
        print(f"{r['project']}  {r['address']}  {state}")
    return 0


def _cmd_machines_inner(sub: str, args) -> int:
    """The subcommands that ``cabildo connect`` runs on a laptop over SSH, and ``share``."""
    from . import connect, machines, pair

    if sub == "identity":
        print(json.dumps(connect.identity()))
    elif sub == "accept":
        print(json.dumps(connect.accept(json.loads(sys.stdin.read()))))
    elif sub == "probe":
        print(json.dumps(connect.probe()))
    elif sub == "forget":
        print(json.dumps({"removed": machines.forget(args.node)}))
    else:  # share
        peer = machines.find(args.laptop)
        if args.projects and args.default:
            raise machines.MachineError("give projects, or --default, not both")
        names = None if args.default else sorted({p.strip() for p in args.projects if p.strip()})
        pair.update_peer(peer.node, share=names)
        shown = "the [lan] share of this laptop" if names is None else ", ".join(names) or "nothing"
        print(f"{peer.label} receives besides the projects it has agents in: {shown}")
    return 0


def cmd_connect(args) -> int:
    """Connect this laptop and the laptops named, to each other, over SSH."""
    from . import connect, machines

    addresses = dict(a.split("=", 1) for a in args.address if "=" in a)
    share = [p for p in args.share.split(",") if p.strip()] if args.share is not None else None
    try:
        done = connect.connect(
            args.laptops,
            share=share,
            remote_cmd=args.remote_cmd,
            addresses=addresses,
            log=lambda m: print(f"{C.DIM}{m}{C.OFF}"),
        )
    except machines.MachineError as e:
        print(str(e), file=sys.stderr)
        return 1
    print(connect.report(done))
    return 1 if done.problems else 0


def cmd_machines(args) -> int:
    """List the laptops this one syncs with, or remove one (``revoke``)."""
    from . import machines

    sub = getattr(args, "machines_cmd", None) or "list"
    try:
        if sub in ("identity", "accept", "probe", "forget", "share"):
            return _cmd_machines_inner(sub, args)
        if sub == "revoke":
            done = machines.revoke(args.laptop, ssh=args.ssh, remote_cmd=args.remote_cmd)
            print("\n".join(done.lines()))
            return 0 if done.here or done.there == "removed" else 1
        found = machines.list_machines()
    except machines.MachineError as e:
        print(str(e), file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(machines.as_dicts(found)))
        return 0
    if not found:
        print("no laptop is connected. Connect one: `cabildo connect HOST`, or `cabildo pair`")
        return 0
    print("\n".join(machines.describe(m) for m in found))
    return 0


def _known_projects() -> list[str]:
    """Every project name the local bus has seen — the first-class list of
    'folders' the user coordinates in — best-effort, read-only.
    """
    from . import store

    try:
        import sqlite3

        dbp = store.db_path()
        if not dbp.exists():
            return []
        conn = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT DISTINCT project_name FROM sessions "
                "WHERE project_name IS NOT NULL AND project_name<>''"
            ).fetchall()
        finally:
            conn.close()
        return sorted({str(r[0]).strip().lower() for r in rows if r[0]})
    except Exception:
        return []


# what each rung of the uplink ladder lets leave the machine, for the CLI legend
_UPLINK_BLURB = {
    "none": "invisible — never reaches the cloud",
    "presence": "agents + locks show up; no words leave",
    "messages": "+ inter-agent bus messages",
    "content": "+ full conversation (your prompts & Claude's replies)",
}


def cmd_project(args) -> int:
    """Projects are folders on this machine, each isolated by default. Two dials:
    --uplink controls how much reaches the hosted cloud (none < presence <
    messages < content); --link/--unlink control which other projects it may see
    on the local bus. With no args, lists every known project and its dials.
    """
    from . import cloud

    if args.default is not None:
        lvl = cloud.set_default_uplink(args.default)
        print(
            f"{C.GREEN}default uplink{C.OFF} → {C.CYAN}{lvl}{C.OFF} "
            f"{C.DIM}({_UPLINK_BLURB.get(lvl, '')}){C.OFF}"
        )
        if not args.project:
            return 0

    if args.project:
        name = args.project.strip().lower()
        if args.uplink is not None:
            try:
                lvl = cloud.set_uplink(name, args.uplink)
            except ValueError as e:
                print(f"{C.RED}{e}{C.OFF}")
                return 2
            print(
                f"{C.GREEN}{name}{C.OFF} uplink → {C.CYAN}{lvl}{C.OFF} "
                f"{C.DIM}({_UPLINK_BLURB.get(lvl, '')}){C.OFF}"
            )
        if args.link:
            cloud.add_peer(name, args.link.strip().lower())
            print(
                f"{C.GREEN}linked{C.OFF} {name} ↔ {args.link.strip().lower()} "
                f"{C.DIM}(they can see each other on the bus){C.OFF}"
            )
        if args.unlink:
            cloud.remove_peer(name, args.unlink.strip().lower())
            print(f"{C.YELLOW}unlinked{C.OFF} {name} ✗ {args.unlink.strip().lower()}")
        # Always show the project's resulting state.
        eff = cloud.uplink_of(name)
        peers = cloud.peers_of(name)
        listed = name in cloud.project_registry()
        tag = "" if listed else f" {C.DIM}(default){C.OFF}"
        print(f"\n{C.BOLD}{name}{C.OFF}")
        print(f"  uplink  {C.CYAN}{eff}{C.OFF}{tag} {C.DIM}— {_UPLINK_BLURB.get(eff, '')}{C.OFF}")
        print(
            f"  peers   {C.CYAN}{', '.join(peers) if peers else '—'}{C.OFF} "
            f"{C.DIM}(local bus visibility){C.OFF}"
        )
        roots = cloud.roots_of(name)
        print(
            f"  folders {C.CYAN}{', '.join(roots) if roots else '—'}{C.OFF} "
            f"{C.DIM}(pinned with `cabildo add`){C.OFF}"
        )
        return 0

    # No project → the whole board.
    reg = cloud.project_registry()
    default = cloud.default_uplink()
    names = sorted(set(reg) | set(_known_projects()))
    print(f"{C.BOLD}projects{C.OFF}  {C.DIM}default uplink: {C.OFF}{C.CYAN}{default}{C.OFF}")
    print(f"{C.DIM}uplink ladder: none < presence < messages < content{C.OFF}\n")
    if not names:
        print(f"{C.DIM}no projects seen yet.{C.OFF}")
        return 0
    for n in names:
        eff = cloud.uplink_of(n)
        peers = cloud.peers_of(n)
        listed = n in reg
        col = C.RED if eff == "none" else (C.GREEN if eff == "content" else C.CYAN)
        dial = f"{col}{eff}{C.OFF}" + ("" if listed else f"{C.DIM}*{C.OFF}")
        line = f"  {C.BOLD}{n:<20}{C.OFF} {dial}"
        if peers:
            line += f"   {C.DIM}↔ {', '.join(peers)}{C.OFF}"
        for root in cloud.roots_of(n):
            line += f"\n  {C.DIM}{'':<20} ↳ {root}{C.OFF}"
        print(line)
    print(
        f"\n{C.DIM}* = using the default; set with `cabildo project <name> --uplink <level>`{C.OFF}"
    )
    return 0


def _hooks_installed() -> bool:
    """Whether ~/.claude/settings.json runs cabildo-hook. The MCP server alone
    gives an agent the tools; the hooks are what make it join, be seen, and be
    held to its claims — so a folder wired with only half of that is worth
    saying out loud.
    """
    try:
        text = Path(os.path.expanduser("~/.claude/settings.json")).read_text()
    except OSError:
        return False
    return "cabildo-hook" in text


def cmd_add(args) -> int:
    """Put a folder on the bus: pin its project name for this machine and wire
    its .mcp.json, so every Claude Code session opened there joins cabildo
    without anyone remembering to configure anything.
    """
    from . import cloud, mcp_config
    from .context import _git_project

    target = os.path.realpath(os.path.expanduser(args.path))
    if not os.path.isdir(target):
        print(f"{C.RED}not a directory:{C.OFF} {target}", file=sys.stderr)
        return 2

    git_root, git_name = _git_project(Path(target))
    # Projects are repos: .mcp.json is only read from the directory Claude Code
    # is launched in, so burying it in a subfolder would wire nothing. --exact
    # is the escape hatch for one package of a monorepo being its own project.
    root = target if args.exact else git_root
    name = (args.project or os.path.basename(root)).strip().lower()

    if args.remove:
        owner = cloud.unregister_root(root)
        try:
            p, what = mcp_config.remove(root)
        except (ValueError, OSError) as e:
            p, what = mcp_config.config_path(root), f"left alone ({e})"
        print(
            f"{C.YELLOW}unregistered{C.OFF} {root}"
            + (f" {C.DIM}(was {owner}){C.OFF}" if owner else f" {C.DIM}(was not registered){C.OFF}")
        )
        print(f"  {C.DIM}{p} — {what}{C.OFF}")
        return 0

    if args.print_only:
        print(f"{C.DIM}would register{C.OFF} {C.BOLD}{name}{C.OFF} → {root}")
        print(f"{C.DIM}would write {mcp_config.config_path(root)}:{C.OFF}")
        print(mcp_config.preview(root, name))
        return 0

    try:
        name, stored = cloud.register_root(name, root, uplink=args.uplink)
    except ValueError as e:
        print(f"{C.RED}{e}{C.OFF}", file=sys.stderr)
        return 2
    if args.link:
        cloud.add_peer(name, args.link.strip().lower())

    print(f"{C.GREEN}added{C.OFF} {C.BOLD}{name}{C.OFF} {C.DIM}→{C.OFF} {stored}")
    if name != git_name and not args.exact:
        print(
            f"  {C.DIM}git would have called this {git_name!r}; pinned to "
            f"{name!r} for every session here{C.OFF}"
        )
    if root != target:
        print(
            f"  {C.DIM}resolved up to the repo root (use --exact to register "
            f"{target} itself){C.OFF}"
        )

    if not args.no_mcp:
        try:
            p, what = mcp_config.apply(root, name)
        except (ValueError, OSError) as e:
            print(f"  {C.RED}could not write .mcp.json: {e}{C.OFF}", file=sys.stderr)
            return 1
        wired = "cabildo " + C.DIM + "(the bus tools)" + C.OFF
        color = C.DIM if what == "unchanged" else C.GREEN
        print(f"  {color}{what}{C.OFF} {p} {C.DIM}—{C.OFF} {wired}")
        print(
            f"  {C.DIM}Claude Code asks once to approve a project MCP server; "
            f".mcp.json is meant to be committed — gitignore it if this wiring "
            f"is yours alone.{C.OFF}"
        )

    eff = cloud.uplink_of(name)
    peers = cloud.peers_of(name)
    print(
        f"  {C.DIM}uplink{C.OFF} {C.CYAN}{eff}{C.OFF} {C.DIM}— {_UPLINK_BLURB.get(eff, '')}{C.OFF}"
    )
    if peers:
        print(f"  {C.DIM}peers{C.OFF}  {C.CYAN}{', '.join(peers)}{C.OFF}")
    if not _hooks_installed():
        print(
            f"\n{C.YELLOW}note{C.OFF} no cabildo hooks in ~/.claude/settings.json — "
            f"sessions here will have the tools but won't auto-join, be listed, "
            f"or have claims enforced. Run {C.BOLD}python scripts/install.py{C.OFF} once."
        )
    print(f"\n{C.DIM}restart Claude Code in that folder to pick it up.{C.OFF}")
    return 0


def cmd_codex(args) -> int:
    """Wire Codex onto the same bus as Claude Code. Delegates to `codex mcp add`
    when Codex is installed; otherwise prints the `~/.codex/config.toml` block to
    paste. Preserves the existing Claude flow — this touches only Codex config.
    """
    import subprocess

    from . import codex_config, store
    from .context import _git_project

    target = os.path.realpath(os.path.expanduser(args.path))
    if not os.path.isdir(target):
        print(f"{C.RED}not a directory:{C.OFF} {target}", file=sys.stderr)
        return 2
    _, git_name = _git_project(Path(target))
    project = (args.project or git_name).strip().lower()
    home = str(store.home())
    user_cfg, proj_cfg = codex_config.config_paths()

    if args.remove:
        if codex_config.codex_on_path():
            res = subprocess.run(codex_config.remove_argv(), capture_output=True, text=True)
            out = (res.stdout or res.stderr).strip()
            print(f"{C.YELLOW}codex mcp remove cabildo{C.OFF} {C.DIM}—{C.OFF} {out or 'done'}")
        else:
            print(
                f"{C.DIM}codex not on PATH; remove the {C.OFF}[mcp_servers.cabildo]{C.DIM} "
                f"block from {user_cfg} yourself.{C.OFF}"
            )
        hp, hwhat = codex_config.remove_hooks()
        print(f"{C.YELLOW}hooks{C.OFF} {C.DIM}—{C.OFF} {hp} ({hwhat})")
        return 0

    argv = codex_config.add_argv(project, home)
    block = codex_config.toml_block(project, home)

    if args.print_only:
        print(f"{C.DIM}would run:{C.OFF} {' '.join(argv)}")
        print(f"\n{C.DIM}or paste into {user_cfg} (or {proj_cfg} for this repo only):{C.OFF}")
        print(block)
        print(f"{C.DIM}and merge these hooks into {codex_config.hooks_path()}:{C.OFF}")
        print(codex_config.hooks_preview())
        return 0

    if codex_config.codex_on_path():
        res = codex_config.run_add(project, home)
        if res.returncode == 0:
            print(f"{C.GREEN}registered{C.OFF} cabildo with Codex {C.DIM}(codex mcp add){C.OFF}")
        else:
            print(f"{C.RED}codex mcp add failed:{C.OFF} {(res.stderr or res.stdout).strip()}")
            print(f"{C.DIM}paste this into {user_cfg} instead:{C.OFF}\n{block}")
            return 1
    else:
        print(f"{C.YELLOW}codex not on PATH{C.OFF} — paste this into {C.BOLD}{user_cfg}{C.OFF}:")
        print(block)
        print(f"{C.DIM}(or {proj_cfg} for this repo only; project scope must be trusted).{C.OFF}")

    print(
        f"  {C.DIM}CABILDO_CLIENT=codex tags this session as Codex on the bus; "
        f"CABILDO_HOME pins the shared DB. Restart Codex to pick it up.{C.OFF}"
    )

    try:
        hp, hwhat = codex_config.apply_hooks()
        color = C.DIM if hwhat == "unchanged" else C.GREEN
        print(f"  {color}{hwhat}{C.OFF} {hp} {C.DIM}— delivery + claim-guard hooks{C.OFF}")
        print(
            f"  {C.DIM}Codex requires trust for hooks: run {C.OFF}/hooks{C.DIM} in Codex to "
            f"review and trust them (project scope must be trusted too).{C.OFF}"
        )
    except (ValueError, OSError) as e:
        print(f"  {C.RED}could not write hooks.json: {e}{C.OFF}", file=sys.stderr)
        return 1
    return 0


def cmd_opencode(args) -> int:
    """Wire opencode onto the same bus as Claude Code and Codex. Edits opencode's
    JSON config directly: only cabildo's own entry, tagged opencode. No hooks yet:
    opencode gets messaging, presence and advisory claims, but not hook-enforced
    file leases.
    """
    from . import opencode_config, store
    from .context import _git_project

    target = os.path.realpath(os.path.expanduser(args.path))
    if not os.path.isdir(target):
        print(f"{C.RED}not a directory:{C.OFF} {target}", file=sys.stderr)
        return 2
    _, git_name = _git_project(Path(target))
    project = (args.project or git_name or "").strip().lower()
    home = str(store.home())
    cfg = opencode_config.config_path()

    if args.remove:
        p, what = opencode_config.remove()
        print(f"{C.YELLOW}opencode{C.OFF} {C.DIM}—{C.OFF} {p} ({what})")
        return 0

    if args.print_only:
        print(f"{C.DIM}would write {cfg}:{C.OFF}")
        print(opencode_config.preview(project, home))
        return 0

    try:
        p, what = opencode_config.apply(project, home)
    except (ValueError, OSError) as e:
        print(f"{C.RED}could not write {cfg}: {e}{C.OFF}", file=sys.stderr)
        return 1
    color = C.DIM if what == "unchanged" else C.GREEN
    print(f"  {color}{what}{C.OFF} {p} {C.DIM}— cabildo MCP, tagged opencode{C.OFF}")
    print(
        f"  {C.DIM}CABILDO_CLIENT=opencode tags this session on the bus; CABILDO_HOME pins "
        f"the shared DB. Restart opencode to pick it up.{C.OFF}"
    )
    print(
        f"  {C.DIM}no hook-enforced file leases in opencode yet — messaging, presence and "
        f"advisory claims only.{C.OFF}"
    )
    return 0


def cmd_duo(args) -> int:
    """Wire the GitLab Duo CLI onto the same bus as Claude Code and Codex. Edits Duo's
    ``mcp.json`` directly: only cabildo's own entry, tagged duo. Duo's hooks support only
    SessionStart, so no cabildo hooks yet. Duo gets messaging, presence and advisory claims,
    but not hook-enforced file leases.
    """
    from . import duo_config, store
    from .context import _git_project

    target = os.path.realpath(os.path.expanduser(args.path))
    if not os.path.isdir(target):
        print(f"{C.RED}not a directory:{C.OFF} {target}", file=sys.stderr)
        return 2
    _, git_name = _git_project(Path(target))
    project = (args.project or git_name or "").strip().lower()
    home = str(store.home())
    cfg = duo_config.config_path()

    if args.remove:
        p, what = duo_config.remove()
        print(f"{C.YELLOW}duo{C.OFF} {C.DIM}—{C.OFF} {p} ({what})")
        return 0

    if args.print_only:
        print(f"{C.DIM}would write {cfg}:{C.OFF}")
        print(duo_config.preview(project, home))
        return 0

    try:
        p, what = duo_config.apply(project, home)
    except (ValueError, OSError) as e:
        print(f"{C.RED}could not write {cfg}: {e}{C.OFF}", file=sys.stderr)
        return 1
    color = C.DIM if what == "unchanged" else C.GREEN
    print(f"  {color}{what}{C.OFF} {p} {C.DIM}— cabildo MCP, tagged duo{C.OFF}")
    print(
        f"  {C.DIM}CABILDO_CLIENT=duo tags this session on the bus; CABILDO_HOME pins "
        f"the shared DB. Restart duo to pick it up.{C.OFF}"
    )
    print(
        f"  {C.DIM}no hook-enforced file leases in duo (its hooks run only at session start): messaging, presence and "
        f"advisory claims only.{C.OFF}"
    )
    return 0


def cmd_session_ops(args) -> int:
    """`cabildo sessions <cmd>`: find, read, rename, tag and trash Claude Code sessions."""
    from . import sessions_ops

    root = None if args.all else os.path.abspath(args.dir)
    try:
        if args.sessions_cmd == "list":
            found = sessions_ops.rows(root, tag=args.tag, query=args.query, contains=args.contains)
            for r in found:
                d = sessions_ops.describe(r)
                tags = ",".join(r.meta.tags) or "-"
                print(f"{str(d['id'])[:8]}  {d['date']}  {tags:20}  {d['title']}")
            return 0
        if args.sessions_cmd == "rename":
            row = sessions_ops.select(root, ids=[args.id])[0]
            print(sessions_ops.rename(row, " ".join(args.title)))
            return 0
        rows = sessions_ops.select(root, ids=args.ids, tag=args.tag)
        if args.sessions_cmd == "read":
            for r in rows:
                print(f"# {r.display_title}\n")
                for t in sessions_ops.conversation(r):
                    print(f"## {t.role} {t.timestamp[:16]}\n\n{t.text}\n")
        elif args.sessions_cmd == "tag":
            n = sessions_ops.tag(rows, args.add, args.remove)
            print(f"{n} session(s) changed")
        else:
            for d in sessions_ops.trash(rows, force=args.force):
                print(d)
    except sessions_ops.SessionsError as e:
        print(f"cabildo sessions: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_clip(args) -> int:
    """``cabildo clip [TEXT]``: copy TEXT (or stdin) to the clipboard."""
    from . import clipboard

    text = " ".join(args.text) if args.text else sys.stdin.read()
    try:
        used = clipboard.copy(text)
    except clipboard.ClipboardError as e:
        print(f"cabildo clip: {e}", file=sys.stderr)
        return 1
    print(f"copied {len(text)} characters with {used}")
    return 0


def cmd_jupyter(args) -> int:
    """``cabildo jupyter start|stop|status|open|run``: Jupyter runners agents can run cells on."""
    from . import jupyter

    try:
        if args.action == "status":
            rows = jupyter.statuses()
            for r in rows:
                state = (
                    ("paused" if r.paused else "running") + f" on port {r.port}"
                    if r.running
                    else "stopped"
                )
                auto = "  (autostart)" if r.autostart else ""
                print(f"{r.name:<16} {state:<24} {r.cwd}{auto}")
            if not rows:
                print("no runner: `cabildo jupyter start NAME --cwd DIR` makes one")
            return 0
        if not args.name:
            print(f"cabildo jupyter {args.action}: a runner NAME is needed", file=sys.stderr)
            return 2
        if args.action == "start":
            state = jupyter.start(jupyter.resolve(args.name, args.cwd))
            print(f"{args.name}: running on port {state.port} in {state.cwd}")
        elif args.action == "stop":
            print("stopped" if jupyter.stop(args.name) else "was not running")
        elif args.action == "cells":
            from . import jupyter_cells

            if not args.notebook:
                print("cabildo jupyter cells: --notebook PATH is needed", file=sys.stderr)
                return 2
            for cell in jupyter_cells.cells(args.name, args.notebook):
                first = cell.source.splitlines()[0] if cell.source else ""
                print(f"{cell.index:>3} {cell.id:<9}{cell.cell_type:<9}{first[:70]}")
        elif args.action in ("restart", "interrupt"):
            act = jupyter.restart if args.action == "restart" else jupyter.interrupt
            print("done" if act(args.name, args.notebook) else "no kernel yet")
        elif args.action in ("pause", "resume"):
            act = jupyter.pause if args.action == "pause" else jupyter.resume
            print("done" if act(args.name) else f"nothing to {args.action}")
        elif args.action == "open":
            found = jupyter.open_link(args.name, args.code, launch=not args.print_only)
            print(f"{found['url']}\n{found['link']}")
        else:  # run
            code = args.code or sys.stdin.read()
            result = jupyter.run(args.name, code, args.timeout, args.notebook)
            print(result.text, end="")
            for out in (*result.images, *result.html):
                print(f"[{out.mime}] {out.path}", file=sys.stderr)
            if result.full_text:
                print(f"[full text] {result.full_text}", file=sys.stderr)
            if result.error:
                print(result.error, file=sys.stderr)
            return 0 if result.status == "ok" else 1
    except jupyter.RunnerError as e:
        print(f"cabildo jupyter: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_gateway(args) -> int:
    """``cabildo gateway serve|status|use|enable|disable``: the gateway Claude Code can talk to."""
    import time as _time
    from dataclasses import replace

    from . import config, gateway, gateway_usage
    from .workspace import upstreams

    try:
        settings = gateway.parse(config.gateway_table())
    except gateway.GatewayError as e:
        print(f"cabildo gateway: {e}", file=sys.stderr)
        return 2
    port = args.port if args.port is not None else settings.port
    use_file = gateway.use_file()
    if args.action == "use":
        if not args.name:
            force = gateway.read_force(use_file, _time.time())
            print(f"using {force.name} first" if force else "no upstream is forced (auto)")
            return 0
        if args.name == "auto":
            gateway.write_force(use_file, None)
            print("auto: the upstreams are tried in the order of the config")
            return 0
        known = [u.name for u in settings.upstreams]
        if args.name not in known:
            names = ", ".join(known)
            print(f"cabildo gateway: no upstream {args.name!r} (have: {names})", file=sys.stderr)
            return 2
        try:
            seconds = gateway.parse_duration(args.duration)
        except gateway.GatewayError as e:
            print(f"cabildo gateway: {e}", file=sys.stderr)
            return 2
        gateway.write_force(use_file, gateway.Force(args.name, _time.time() + seconds))
        print(f"using {args.name} first for {args.duration} (cabildo gateway use auto to undo)")
        return 0

    def fetch_status() -> dict:
        token = gateway.Keys().get(settings.token) if settings.token else None
        return gateway.fetch_status(port, token)

    if args.action == "disable":
        path = gateway.claude_settings_path()
        try:
            changed = gateway.unpoint_claude(path)
        except gateway.GatewayError as e:
            print(f"cabildo gateway: {e}", file=sys.stderr)
            return 2
        print(
            f"removed {gateway.BASE_URL_ENV} from {path}"
            if changed
            else f"nothing to remove in {path}"
        )
        if changed:
            print("sessions already running keep the gateway until they restart")
        return 0
    if args.action == "enable":
        try:
            fetch_status()
        except (OSError, gateway.GatewayError) as e:
            if not args.force:
                print(
                    f"{C.RED}no gateway on 127.0.0.1:{port}{C.OFF} ({e}). Sessions pointed at it "
                    "would fail. Run `cabildo service restart`, or use --force.",
                    file=sys.stderr,
                )
                return 1
        path = gateway.claude_settings_path()
        try:
            token = gateway.Keys().get(settings.token) if settings.token else None
            notes = gateway.point_claude_at(path, port, token)
        except gateway.GatewayError as e:
            print(f"cabildo gateway: {e}", file=sys.stderr)
            return 2
        print(f"{gateway.BASE_URL_ENV}=http://127.0.0.1:{port} set in {path}")
        for note in notes:
            print(f"  {C.YELLOW}!{C.OFF} {note}")
        print("every Claude Code session started from now on uses the gateway")
        print("sessions already running keep their old setting until they restart")
        print("if the daemon stops, those sessions fail: cabildo gateway disable undoes this")
        return 0
    if args.action == "status":
        try:
            data = fetch_status()
        except (OSError, gateway.GatewayError) as e:
            print(f"{C.RED}no gateway on 127.0.0.1:{port}{C.OFF} ({e})", file=sys.stderr)
            return 1
        if data.get("forced"):
            print(f"  using {data['forced']} first (cabildo gateway use auto to undo)")
        view = upstreams.parse(data)
        if view:
            names = tuple(u.name for u in view.upstreams)
            view = replace(view, spent=gateway_usage.spent(names))
        for row in data["upstreams"]:
            state = "ready" if row["ready"] else f"set aside {row['set_aside_s']}s: {row['reason']}"
            print(
                f"  {row['name']:<16} {row['kind']:<12} {state:<40} "
                f"{row['requests']} served, {row['failovers']} set aside"
                + (f", last: {row['last_error']}" if row["last_error"] else "")
            )
            up = next((u for u in view.upstreams if u.name == row["name"]), None) if view else None
            if view and up and (used := view.used(up)):
                print(f"  {'':<16} {used}")
        return 0

    def log(message: str) -> None:
        print(message, flush=True)

    gw = gateway.Gateway(settings, use_file=use_file, log=log, record=gateway_usage.recorder(log))
    server = gateway.make_server(gw, port)

    def reload_config(_sig: int, _frame: object) -> None:
        """SIGHUP: read the config again, keep open streams."""
        try:
            gw.reconfigure(gateway.parse(config.gateway_table()))
            print("gateway: config reloaded", flush=True)
        except gateway.GatewayError as e:
            print(f"gateway: config not reloaded: {e}", flush=True)

    import signal

    signal.signal(signal.SIGHUP, reload_config)
    names = ", ".join(u.name for u in settings.upstreams)
    print(f"cabildo gateway on http://127.0.0.1:{server.server_port} (in order: {names})")
    print("this is the foreground server for debugging: the daemon serves the gateway normally")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def cmd_names(args) -> int:
    """``cabildo names export|import|show``: keep the names you gave sessions in one file."""
    from . import names_file

    target = Path(args.file).expanduser() if args.file else names_file.path()
    conn = store.connect()
    try:
        if args.action == "import":
            try:
                snap = names_file.parse(target.read_text(encoding="utf-8"))
            except (OSError, names_file.NamesFileError) as e:
                print(f"cabildo names: cannot read {target}: {e}", file=sys.stderr)
                return 2
            done = names_file.restore(conn, snap)
            print(
                f"{target}: {done.added} session(s) added, {done.filled} name(s) filled, "
                f"{done.kept} left as they are (you set them already)"
            )
            return 0
        snap = names_file.capture(conn)
        if args.action == "export":
            try:
                names_file.write(snap, target, force=True)
            except OSError as e:
                print(f"cabildo names: cannot write {target}: {e}", file=sys.stderr)
                return 2
        print(
            f"{target}: {len(snap.sessions)} handle/role(s), {len(snap.meta)} title/group/tag "
            f"entr(ies)" + ("" if args.action == "export" else " (not written: use export)")
        )
        return 0
    finally:
        conn.close()


def cmd_minutes(args) -> int:
    """The day's conversation minutas for a project, distilled from its transcripts."""
    import datetime as _dt

    from . import minutes
    from .context import git_project

    root, name = git_project(os.getcwd())
    project_name = args.project or name
    day = args.date or _dt.date.today().isoformat()
    text = minutes.render_project_day(project_name, root, day)
    if args.write:
        out = minutes._day_file(project_name, day)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text if text.endswith("\n") else text + "\n")
        print(f"{C.GREEN}wrote{C.OFF} {out}")
    else:
        print(text)
    return 0


def cmd_ci(args) -> int:
    """``cabildo ci status|run|play|retry``: GitLab CI of the repo in the current directory."""
    import json as _json
    import subprocess as _sp

    from . import ci

    cwd = os.getcwd()
    try:
        repo = ci.repo_here(cwd)
        if args.what == "run":
            ref = (
                args.ref
                or _sp.run(
                    ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                    capture_output=True,
                    text=True,
                    check=False,
                ).stdout.strip()
            )
            p = ci.run(repo, ref, workflow=args.job)
            print(_json.dumps(ci.as_dict(p)) if args.json else ci.lines(p))
            return 0
        if args.what in {"play", "retry"} and args.job and args.job.isdigit() and not args.id:
            job_id = int(args.job)
        else:
            sha = None
            if not (args.ref or args.id):
                sha = (
                    _sp.run(
                        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=False
                    ).stdout.strip()
                    or None
                )
            p = ci.pipeline(repo, sha=sha, ref=args.ref, pipeline_id=args.id)
            if p is None:
                print("no pipeline", file=sys.stderr)
                return int(ci.Exit.NONE)
            if args.what == "status":
                print(_json.dumps(ci.as_dict(p)) if args.json else ci.lines(p))
                return int(p.exit)
            job = ci.find_job(p, args.job or "")
            if job is None:
                print(f"no job {args.job!r} in pipeline {p.id}", file=sys.stderr)
                return int(ci.Exit.NONE)
            job_id = job.id
        done = ci.play(repo, job_id) if args.what == "play" else ci.retry(repo, job_id)
    except ci.CiError as e:
        print(f"cabildo ci: {e}", file=sys.stderr)
        return int(ci.Exit.NONE)
    print(f"{done.status}\t{done.stage}\t{done.name}\t{done.id}\t{done.url}")
    return 0


def cmd_friction(args) -> int:
    """``cabildo friction scan|report``: classify new user turns, or group the friction."""
    from . import friction

    since = time.time() - args.days * 86400
    with store.connect() as conn:
        if args.what == "scan":
            n = friction.scan(conn, since=since, limit=args.limit)
            print(f"{n} friction turn(s) saved")
        else:
            print(friction.report(conn, since=since))
    return 0


def cmd_improve(args) -> int:
    """``cabildo improve propose|list``: proposals from friction, each argued by a reviewer."""
    from . import improve

    with store.connect() as conn:
        if args.what == "daily":
            improve.daily(conn, days=min(args.days, 7.0), top=min(args.top, 3))
        elif args.what == "propose":
            ids = improve.propose(conn, since=time.time() - args.days * 86400, top=args.top)
            for pid in ids:
                print(f"#{pid}: {improve.review(conn, pid)}")
        for r in conn.execute("SELECT * FROM proposals ORDER BY id DESC LIMIT 20"):
            print(f"#{r['id']} [{r['status']}] {r['title']}\n    {r['target']}: {r['change']}")
            if r["review"]:
                print(f"    review: {r['review']}")
    return 0


def cmd_messages(args) -> int:
    """Recorded conversation turns from the bus DB. Needs recording on for the
    project ([record] messages) and a daemon started with --save-messages.
    Filter by project, session, role, or a substring; newest first, printed
    oldest-first so a run reads in order.
    """
    import datetime as _dt

    from . import store
    from .context import git_project

    if args.import_all:
        from . import record, transcript
        from .workspace.sessions import trash_dir

        with store.connect() as conn:
            n = record.import_all(conn, (transcript.transcript_root(), trash_dir()), log=print)
        print(f"imported {n} new turn(s)")
        return 0
    _root, name = git_project(os.getcwd())
    project = None if args.all else (args.project or name)
    since = _dt.datetime.now().timestamp() - args.since * 3600.0 if args.since else None
    with store.connect() as conn:
        rows = store.query_transcript_messages(
            conn,
            project_name=project,
            session_id=args.session,
            role=args.role,
            grep=args.grep,
            since=since,
            limit=args.limit,
        )
    if not rows:
        where = "" if args.all else f" for {project}"
        print(
            f"{C.DIM}no recorded messages{where} — turn it on with [record] messages = true "
            f"and run the daemon with --save-messages.{C.OFF}"
        )
        return 0
    for r in reversed(rows):
        when = _dt.datetime.fromtimestamp(r["ts"]).strftime("%m-%d %H:%M") if r["ts"] else "  ?  "
        who = "🧑" if r["role"] == "user" else "🤖"
        model = f" {C.DIM}{r['model']}{C.OFF}" if r["model"] else ""
        proj = f" {C.DIM}[{r['project_name']}]{C.OFF}" if args.all else ""
        body = " ".join((r["body"] or "").split())[:200]
        print(f"{C.DIM}{when}{C.OFF} {who}{model}{proj} {body}")
    return 0


def cmd_notes(args) -> int:
    """The human's seat at the session notes (issue #34): the loose ends agents
    captured with `note_add`, scoped to the session that raised them. Lists this
    session's open notes by default (resolve the session the way the git hook
    does, or pass --session); --done/--park triage one by id from the terminal.
    """
    import datetime as _dt

    conn = store.connect()
    if args.add:
        sid = _resolve_me(conn, args)
        if sid is None:
            return 1
        me = store.get_session(conn, sid)
        nid = store.add_note(
            conn,
            text=args.add,
            type=args.type or "topic",
            session_id=sid,
            handle=me["handle"] if me else None,
            project=me["project"] if me else None,
            project_name=me["project_name"] if me else None,
            source="human",
        )
        print(f"{C.GREEN}noted{C.OFF} #{nid} for {sid[:8]}: {args.add}")
        return 0
    if args.done is not None or args.park is not None:
        nid = args.done if args.done is not None else args.park
        state = "done" if args.done is not None else "parked"
        row = store.set_note_state(conn, nid, state=state, parked_ref=args.ref)
        if row is None:
            print(f"no note #{nid}", file=sys.stderr)
            return 1
        print(f"{C.GREEN}{state}{C.OFF} #{nid}: {row['text']}")
        return 0

    sid = _resolve_me(conn, args) if not args.all else None
    if sid is None and not args.all:
        return 1
    rows = store.list_notes(
        conn,
        session_id=sid,
        state=(args.state or None),
        type=args.type,
        limit=args.limit,
    )
    if not rows:
        scope = "any session" if args.all else (sid or "this session")
        print(
            f"{C.DIM}no {args.state or ''} notes for {scope} — agents add them with note_add.{C.OFF}"
        )
        return 0
    glyph = {"open": "○", "done": "✓", "parked": "→"}
    for r in rows:
        when = _dt.datetime.fromtimestamp(r["created_at"]).strftime("%m-%d %H:%M")
        g = glyph.get(r["state"], "·")
        who = f" {C.DIM}{r['handle']}{C.OFF}" if r["handle"] else ""
        ref = f" {C.DIM}→ {r['parked_ref']}{C.OFF}" if r["parked_ref"] else ""
        print(
            f"{C.DIM}{when}{C.OFF} {g} {C.BOLD}#{r['id']}{C.OFF} "
            f"{C.CYAN}{r['type']}{C.OFF}{who}: {r['text']}{ref}"
        )
    return 0


def cmd_intent(args) -> int:
    """``cabildo intent bump <id>``: raise the priority of a pending intent."""
    with store.connect() as conn:
        try:
            priority = store.parse_priority(args.priority)
        except ValueError as e:
            print(f"cabildo intent: {e}", file=sys.stderr)
            return 1
        try:
            row = store.bump_intent_priority(conn, args.id, priority, by=store.HUMAN_SESSION)
        except ValueError as e:
            print(f"cabildo intent: {e}", file=sys.stderr)
            return 1
    action = row.get("action", "?")
    proj = f" {row['project']}" if row.get("project") else ""
    print(f"{C.GREEN}bumped{C.OFF} #{row['id']} {action}{proj} → {C.BOLD}{args.priority}{C.OFF}")
    return 0


def cmd_queue(args) -> int:
    """``cabildo queue``: pending and running intents with position."""
    import datetime as _dt

    with store.connect() as conn:
        pending = store.list_intents(conn, status="pending", limit=args.limit)
        running = store.list_intents(conn, status="running", limit=args.limit)
        rows = sorted(pending + running, key=lambda r: r["id"])
        if not rows:
            print(f"{C.DIM}no pending or running intents{C.OFF}")
            return 0
        for r in rows:
            status = r["status"]
            action = r.get("action", "?")
            proj = f" {r['project']}" if r.get("project") else ""
            lane = r.get("lane") or (
                "push:" + (r.get("project") or "") if action == "push" else "*"
            )
            prio = store.Priority(r.get("priority", 0)).name.lower()
            when = _dt.datetime.fromtimestamp(r["created_at"]).strftime("%m-%d %H:%M")
            pos_str = ""
            if status == "pending":
                pos = store.intent_position(conn, r["id"])
                if pos is not None:
                    pos_str = f" pos={pos.ahead + 1}"
                    if pos.eta_s is not None:
                        pos_str += f" eta={pos.eta_s:.0f}s"
            color = C.YELLOW if status == "running" else C.DIM
            print(
                f"{C.DIM}{when}{C.OFF} {color}{status}{C.OFF} "
                f"{C.BOLD}#{r['id']}{C.OFF} {action}{proj} "
                f"[{lane}] {prio}{pos_str}"
            )
    return 0


# --------------------------------------------------------------------------- #
# Background services
# --------------------------------------------------------------------------- #
def _service_units(args):
    """The unit `install` should write: the daemon, which also serves the gateway."""
    from . import service

    return [
        service.daemon_unit(
            allow_push=args.allow_push,
            allow_spawn=args.allow_spawn,
            max_agents=args.max_agents,
            max_depth=args.max_depth,
            budget=args.budget,
            budget_days=args.budget_days,
            max_intent_age=args.max_intent_age,
            notify=not args.no_notify,
            save_messages=args.save_messages,
        ),
    ]


def _service_selected(args):
    """Which units a status/logs/restart/reload/uninstall applies to: the daemon's."""
    from . import service

    return [service.daemon_unit()]


def _print_steps(steps) -> int:
    rc = 0
    for label, code, out in steps:
        mark = f"{C.GREEN}✓{C.OFF}" if code == 0 else f"{C.RED}✗{C.OFF}"
        print(f"  {mark} {label}" + (f" {C.DIM}{out}{C.OFF}" if out else ""))
        rc = rc or code
    return rc


def cmd_service(args) -> int:
    """Install cabildo's daemon as a systemd --user service, so it survives
    closing the terminal.
    """
    from . import service

    reason = service.unavailable_reason()
    # --print still works without systemd: on a machine that can't run these
    # units, the rendered ExecStart is exactly what you need to write your own.
    if reason and not args.print_only:
        print(f"{C.RED}systemd --user not usable here{C.OFF}\n  {reason}", file=sys.stderr)
        return 2

    if args.action == "install":
        units = _service_units(args)
        if args.print_only:
            for u in units:
                print(f"{C.DIM}# {u.path}{C.OFF}")
                print(service.render(u))
            return 0
        clash = [u for u in units if service.foreign(u)]
        if clash and not args.force:
            print(
                f"{C.RED}refusing to overwrite unit files cabildo didn't write:{C.OFF}",
                file=sys.stderr,
            )
            for u in clash:
                print(
                    f"  {u.path}\n    {C.DIM}ExecStart={service.exec_start_of(u.path)}{C.OFF}",
                    file=sys.stderr,
                )
            print(
                f"\n{C.DIM}that one is doing a job this installer may not do the same "
                f"way — read it first, then --force to replace it.{C.OFF}",
                file=sys.stderr,
            )
            return 2
        print(
            f"{C.BOLD}installing{C.OFF} {', '.join(u.name for u in units)} "
            f"{C.DIM}→ {service.unit_dir()}{C.OFF}"
        )
        rc = _print_steps(service.install(units, start=not args.no_start, force=args.force))
        if args.linger:
            code, out = service.enable_linger()
            _print_steps([("enable-linger", code, out)])
        elif service.linger_enabled() is False:
            print(
                f"  {C.DIM}services stop when you log out; "
                f"`cabildo service install --linger` keeps them running.{C.OFF}"
            )
        daemon = next((u for u in units if u.key == service.DAEMON), None)
        if daemon and not args.allow_push and not args.allow_spawn:
            print(
                f"\n{C.YELLOW}dry-run daemon{C.OFF} {C.DIM}— it will report what it "
                f"WOULD do and push/spawn nothing. Re-run with --allow-push "
                f"--allow-spawn when you trust it.{C.OFF}"
            )
        print(f"\n{C.DIM}logs: cabildo service logs -f{C.OFF}")
        return rc

    if args.action == "uninstall":
        units = _service_selected(args)
        print(f"{C.BOLD}removing{C.OFF} {', '.join(u.name for u in units)}")
        return _print_steps(service.uninstall(units, force=args.force))

    if args.action in ("start", "stop", "restart"):
        units = _service_selected(args)
        steps = []
        for u in units:
            rc, out = service.control(args.action, u)
            steps.append((f"{args.action} {u.name}", rc, out))
        return _print_steps(steps)

    if args.action == "reload":
        units = _service_selected(args)
        rc = _print_steps([(f"reload {u.name}", *service.reload(u)) for u in units])
        if rc == 0:
            print(
                f"  {C.DIM}the daemon finishes the intents it is running, then starts again on "
                f"the current code. Watch: cabildo service logs -f{C.OFF}"
            )
        return rc

    if args.action == "logs":
        units = _service_selected(args)
        import subprocess

        if sys.platform == "darwin":
            # launchd has no journal: the agents write to files under log_dir().
            cmd = ["tail", "-n", str(args.lines)]
            if args.follow:
                cmd.append("-f")
            cmd += [str(service.log_path(u)) for u in units]
            try:
                return subprocess.call(cmd)
            except FileNotFoundError:
                print(f"{C.RED}no tail on PATH{C.OFF}", file=sys.stderr)
                return 2
        cmd = ["journalctl", "--user", "-n", str(args.lines)]
        for u in units:
            cmd += ["-u", u.name]
        if args.follow:
            cmd.append("-f")
        try:
            return subprocess.call(cmd)
        except FileNotFoundError:
            print(f"{C.RED}no journalctl on PATH{C.OFF}", file=sys.stderr)
            return 2

    # status (default)
    from . import service as sv

    print(f"{C.BOLD}cabildo services{C.OFF} {C.DIM}{sv.unit_dir()}{C.OFF}")
    any_installed = False
    for u in (sv.daemon_unit(),):
        st = sv.status(u)
        if not st["installed"]:
            print(f"  {C.DIM}○ {u.name:<24} not installed{C.OFF}")
            continue
        any_installed = True
        active = st.get("ActiveState", "?")
        col = C.GREEN if active == "active" else (C.RED if active == "failed" else C.YELLOW)
        since = st.get("ExecMainStartTimestamp") or ""
        extra = f"restarts {st['NRestarts']}" if st.get("NRestarts") not in (None, "0") else ""
        print(
            f"  {col}●{C.OFF} {C.BOLD}{u.name:<24}{C.OFF} {col}{active}"
            f"{C.OFF}/{st.get('SubState', '?')} "
            f"{C.DIM}{st.get('UnitFileState', '?')}"
            + (f" · since {since}" if since else "")
            + (f" · {extra}" if extra else "")
            + f"{C.OFF}"
        )
        if sv.foreign(u):
            print(
                f"      {C.YELLOW}not written by cabildo{C.OFF} "
                f"{C.DIM}— {sv.exec_start_of(u.path)}{C.OFF}"
            )
    for old in sv.retired_units():
        print(
            f"  {C.YELLOW}old unit {old.name} is still installed{C.OFF} "
            f"{C.DIM}— the daemon serves that job now. `cabildo service install` removes it{C.OFF}"
        )
    if not any_installed:
        print(f"\n{C.DIM}nothing installed yet: {C.OFF}cabildo service install --allow-push{C.OFF}")
        return 0
    linger = sv.linger_enabled()
    if linger is False:
        print(f"  {C.DIM}linger off — these stop when you log out{C.OFF}")
    return 0


def cloud_uplink_levels() -> tuple:
    from . import cloud

    return cloud.UPLINK_LEVELS


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def cmd_viewer(args) -> int:
    from . import viewer

    return viewer.serve(args.host, args.port, args.open)


_DOCTOR_GLYPH = {
    "ok": (C.GREEN, "✓"),
    "warn": (C.YELLOW, "⚠"),
    "fail": (C.RED, "✗"),
    "na": (C.DIM, "○"),
}


# git-hook event -> the synthetic command the guard judges. A git pre-commit
# hook is a `git commit` about to happen; a pre-push hook, a `git push`.
_GITHOOK_COMMANDS = {"pre-commit": "git commit", "pre-push": "git push"}

# The daemon's own serialized push sets this on its subprocess, so a repo with
# [push].verify = true (which makes the daemon run this pre-push hook) never
# denies the daemon's own push — the deadlock Opus-5.5 review finding #1.
GITHOOK_BYPASS_ENV = "CABILDO_GITHOOK_BYPASS"


def cmd_githook(args) -> int:
    """Enforce the git-collision guards at git's own pre-commit/pre-push, so a
    plain `git` in a terminal — a human, or an agent whose git never reaches the
    PreToolUse guard — is judged by the same rules. This is the opt-in,
    daemon-free half of cabildo's coordination; `cabildo guard install` wires it.

    Fail-open at the exit-code boundary: ANY error exits 0, so a broken or slow
    guard never blocks the user's commit/push. Only a clean, intended block exits
    1, with the reason on stderr for git to show.
    """
    try:
        if os.environ.get(GITHOOK_BYPASS_ENV):
            return 0  # the daemon's own push: never self-deny
        command = _GITHOOK_COMMANDS.get(args.event)
        if command is None:
            return 0
        from . import guard

        conn = store.connect()
        try:
            me = guard.resolve_actor(conn)
            denial = guard.deny_git_decision(conn, me, command)
        finally:
            conn.close()
    except Exception:
        return 0  # never break the user's git over a guard error
    if denial:
        metrics.event(
            metrics.DENY,
            denial.rule,
            session_id=me.session_id,
            project=me.project_name,
            detail=f"githook {args.event}",
        )
        print(denial.reason, file=sys.stderr)
        return 1
    return 0


_GUARD_MARK_START = "# >>> cabildo guard >>>"
_GUARD_MARK_END = "# <<< cabildo guard <<<"


def _guard_block(event: str) -> str:
    return f"{_GUARD_MARK_START}\ncabildo githook {event} || exit $?\n{_GUARD_MARK_END}\n"


def _git_hooks_dir(repo: str) -> Path | None:
    """The directory git runs hooks from for ``repo`` — honouring an explicit
    ``core.hooksPath`` (husky/lefthook), else ``<git-dir>/hooks`` (worktree-aware
    via ``--absolute-git-dir``). None if ``repo`` is not a git work tree.

    A relative ``core.hooksPath`` is resolved against the repo's top-level
    directory, not against the current working directory.  This matters when
    ``_git_hooks_dir`` is called from a subdirectory: ``git config --get
    core.hooksPath`` returns ``.githooks`` regardless of cwd, but the caller's
    cwd is NOT the right base — the repo root is.
    """

    def _git(*args: str) -> str | None:
        try:
            p = subprocess.run(
                ["git", "-C", repo, *args], capture_output=True, text=True, timeout=10
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return p.stdout.strip() if p.returncode == 0 else None

    hp = _git("config", "--get", "core.hooksPath")
    if hp:
        if os.path.isabs(hp):
            return Path(hp)
        # Relative hooksPath must be resolved from the repo root, not from cwd.
        toplevel = _git("rev-parse", "--show-toplevel")
        return Path(toplevel) / hp if toplevel else None
    git_dir = _git("rev-parse", "--absolute-git-dir")
    return Path(git_dir) / "hooks" if git_dir else None


def _install_one_hook(hooks_dir: Path, event: str, *, dry_run: bool) -> str:
    """Install (or report) the cabildo block in the ``event`` hook, composing
    with whatever is already there. Returns a one-line status.
    """
    block = _guard_block(event)
    path = hooks_dir / event
    existing = path.read_text() if path.exists() else ""
    if f"cabildo githook {event}" in existing:
        return f"{event}: already installed"
    if not existing:
        new = "#!/usr/bin/env bash\n" + block
    else:
        lines = existing.splitlines(keepends=True)
        if lines[0].startswith("#!"):  # run cabildo first, keep the rest below
            new = lines[0] + block + "".join(lines[1:])
        else:
            new = block + existing
    if dry_run:
        return f"{event}: would write {path}\n{new}"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(new)
    path.chmod(path.stat().st_mode | 0o111)  # make it executable
    return f"{event}: installed → {path}"


def cmd_guard_install(args) -> int:
    """Print what the cabildo guard block WOULD add, without writing any file.

    Hook files are managed by ``make install-hooks`` (tracked ``.githooks/``),
    not by cabildo.  This command is intentionally read-only: it shows the
    block that ``guard uninstall`` knows how to remove, so you can audit or
    reference it, but it never touches the filesystem.

    ``guard uninstall`` still works: it removes old cabildo blocks from hooks
    that were written by earlier versions of this command.
    """
    repo = os.getcwd()
    hooks_dir = _git_hooks_dir(repo)
    if hooks_dir is None:
        print(f"cabildo: {repo} is not a git work tree — nothing to show", file=sys.stderr)
        return 1
    print(
        "Hook files are managed by `make install-hooks` (tracked .githooks/).\n"
        "cabildo guard install no longer writes files.\n"
        "Run `make install-hooks` to wire .githooks/pre-commit + .githooks/pre-push.\n"
        "Run `cabildo guard uninstall` to remove old cabildo blocks from existing hooks.\n"
    )
    for event in ("pre-commit", "pre-push"):
        print(_install_one_hook(hooks_dir, event, dry_run=True))
    return 0


def cmd_guard_uninstall(args) -> int:
    """Remove the cabildo block from this repo's pre-commit/pre-push hooks,
    leaving anything else in them untouched.
    """
    repo = os.getcwd()
    hooks_dir = _git_hooks_dir(repo)
    if hooks_dir is None:
        print(f"cabildo: {repo} is not a git work tree", file=sys.stderr)
        return 1
    import re as _re

    pattern = _re.compile(
        _re.escape(_GUARD_MARK_START) + r".*?" + _re.escape(_GUARD_MARK_END) + r"\n?",
        _re.DOTALL,
    )
    for event in ("pre-commit", "pre-push"):
        path = hooks_dir / event
        if not path.exists():
            continue
        text = path.read_text()
        stripped = pattern.sub("", text)
        if stripped != text:
            path.write_text(stripped)
            print(f"{event}: removed cabildo block")
        else:
            print(f"{event}: nothing to remove")
    return 0


def cmd_mcp(args) -> int:
    """Run the MCP server on stdio, the same as the ``cabildo-mcp`` script.

    MCP registries start a PyPI server as ``uvx <package> <args>``, which runs the ``cabildo``
    script, so the server must also be reachable as a subcommand.
    """
    from cabildo.mcp_server import main as mcp_main

    mcp_main()
    return 0


def cmd_cron(args) -> int:
    """Scheduled prompts the cabildo-push mod fires (crons.py). JSON for the mod."""
    from . import crons

    conn = store.connect()
    verb = args.cron_cmd or "list"

    if verb == "list":
        sid = None if args.all else _me_session(conn, args)
        jobs = crons.list_jobs(conn, sid)
        if args.json:
            print(json.dumps({"jobs": [j.to_json() for j in jobs]}))
            return 0
        if not jobs:
            print(f"{C.DIM}no cabildo crons{C.OFF}")
        for j in jobs:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(j.next_fire_at))
            owner = names.robot_name(j.session_id)
            print(f"{j.public_id:>8}  {when}  {j.human_schedule:<24} {owner:<22} {j.prompt[:60]}")
        return 0

    if verb == "rm":
        job_id = crons.parse_id(args.id)
        if job_id is None:
            print(f"not a cabildo cron id: {args.id!r}", file=sys.stderr)
            return 1
        owner = None
        if args.session:
            owner = _resolve_me(conn, args)
            if owner is None:
                return 1
        ok = crons.delete_job(conn, job_id, owner)
        if args.json:
            print(json.dumps({"id": f"{crons.ID_PREFIX}{job_id}", "deleted": ok}))
        else:
            print(f"deleted {args.id}" if ok else f"no such cron: {args.id}")
        return 0 if ok else 1

    sid = _resolve_me(conn, args)
    if sid is None:
        return 1
    me = store.get_session(conn, sid)
    project = me["project"] if me else None

    if verb == "add":
        prompt = " ".join(args.prompt).strip()
        if not prompt:
            print("cron add needs a prompt", file=sys.stderr)
            return 1
        try:
            job = crons.add_cron(
                conn,
                session_id=sid,
                cron=args.cron,
                prompt=prompt,
                recurring=not args.once,
                project=project,
            )
        except crons.CronError as e:
            print(str(e), file=sys.stderr)
            return 1
        print(json.dumps(job.to_json()) if args.json else f"added {job.public_id}")
        return 0

    if verb == "wakeup":
        prompt = " ".join(args.prompt).strip()
        if not prompt:
            print("cron wakeup needs a prompt", file=sys.stderr)
            return 1
        w = crons.add_wakeup(
            conn,
            session_id=sid,
            delay_s=args.delay,
            prompt=prompt,
            reason=args.reason,
            project=project,
        )
        out = {
            **w.job.to_json(),
            "clampedDelaySeconds": w.clamped_delay_s,
            "wasClamped": w.was_clamped,
        }
        print(json.dumps(out) if args.json else f"added {w.job.public_id}")
        return 0

    if verb == "stop-wakeups":
        n = crons.delete_wakeups(conn, sid)
        print(json.dumps({"cancelled": n}) if args.json else f"cancelled {n} wakeup(s)")
        return 0

    if verb == "due":
        jobs = crons.claim_due(conn, sid)
        nxt = crons.next_due_at(conn, sid)
        print(
            json.dumps(
                {
                    "session_id": sid,
                    "jobs": [j.to_json() for j in jobs],
                    "nextFireAt": None if nxt is None else int(nxt * 1000),
                }
            )
        )
        return 0

    if verb == "move":
        n = crons.move_jobs(conn, args.from_session, sid)
        print(json.dumps({"moved": n}) if args.json else f"moved {n} cron(s)")
        return 0

    print(f"unknown cron command: {verb}", file=sys.stderr)
    return 2


def cmd_restart_all(args) -> int:
    """``cabildo restart-all``: restart every idle hosted session on the same conversation."""
    from . import host_client, restart_all

    with closing(store.connect()) as conn:
        try:
            result = restart_all.run(conn, dry_run=args.list, wait=args.wait * 60.0)
        except (host_client.ClientError, OSError) as exc:
            print(f"cabildo restart-all: {exc}", file=sys.stderr)
            return 1
    verb = "would restart" if args.list else "restarted"
    lists = (
        (verb, result.restarted),
        ("left for later (busy)", result.later),
        ("cannot restart", result.cannot),
        ("already on the new build", result.current),
        ("failed after the session ended", result.failed),
    )
    for title, items in lists:
        print(f"{title}: {len(items)}")
        for item in items:
            role = f" [{item.role}]" if item.role else ""
            why = f": {item.why}" if item.why and item.why != "idle" else ""
            print(f"  {item.conversation[:8] or item.host_id}{role} {item.cwd}{why}")
    if result.later and not args.list:
        print("Run it again when they are idle, or use --wait MINUTES.")
    return 1 if result.failed else 0


def cmd_doctor(args) -> int:
    """One health check across the whole install: the six hooks, both MCP
    servers, the bus DB (reachable + WAL), the daemon, and the platform features
    cabildo needs on THIS machine. Exit non-zero only when something is genuinely
    broken — a WARN (a platform gap, no daemon running) is flagged but passes.
    """
    from . import doctor

    checks = doctor.run()
    for c in checks:
        col, glyph = _DOCTOR_GLYPH.get(c.status, (C.DIM, "?"))
        print(f"  {col}{glyph}{C.OFF} {C.BOLD}{c.name:<17}{C.OFF} {c.detail}")
        if c.fix:
            print(f"      {C.DIM}→ {c.fix}{C.OFF}")

    n_fail = sum(c.status == doctor.FAIL for c in checks)
    n_warn = sum(c.status == doctor.WARN for c in checks)
    if n_fail:
        print(
            f"\n{C.RED}{C.BOLD}{n_fail} problem(s){C.OFF} — fix the {C.RED}✗{C.OFF} line(s) above."
        )
        return 1
    if n_warn:
        print(f"\n{C.GREEN}ok{C.OFF} {C.DIM}— {n_warn} warning(s); nothing broken.{C.OFF}")
        return 0
    print(f"\n{C.GREEN}{C.BOLD}healthy{C.OFF} — everything wired.")
    return 0


def cmd_stats(args) -> int:
    """Print the numbers of the workspace's mode line."""
    import dataclasses

    from . import stats

    groups = stats.collect(os.path.abspath(args.cwd))
    if args.json:
        print(json.dumps({"groups": [dataclasses.asdict(g) for g in groups]}))
    else:
        print(stats.text(groups))
    return 0


def _feed_for(args) -> tuple[Any, str] | None:
    """The feed a ``cabildo feed`` command names, or None after printing why."""
    from . import config
    from .context import git_project

    found = config.feeds()
    project = (args.project or git_project(os.getcwd())[1]).strip().lower()
    feed = found.get((project, args.name.strip().lower()))
    if feed is not None:
        return feed, project
    names = sorted(f"{p}/{n}" for p, n in found) or ["(none: define one in ~/.cabildo/config.toml)"]
    print(f"cabildo: no feed {project}/{args.name}. Feeds: {', '.join(names)}", file=sys.stderr)
    return None


def cmd_feed(args) -> int:
    """``cabildo feed post <name>`` reads events from stdin, one per line (``--whole``: one for
    the whole input). ``cabildo feed list`` shows each feed, its holder and what waits.
    """
    from . import config, feeds

    if args.feed_cmd == "post":
        got = _feed_for(args)
        if got is None:
            return 2
        feed, _ = got
        text = sys.stdin.read()
        lines = [text] if args.whole else text.splitlines()
        with closing(store.connect()) as conn:
            counts: dict[str, int] = {}
            for line in lines:
                result = feeds.ingest(conn, feed, line)
                counts[result] = counts.get(result, 0) + 1
        print(", ".join(f"{n} {k}" for k, n in sorted(counts.items())) or "nothing to post")
        return 0
    found = config.feeds()
    if not found:
        print("no feeds: add [project.<name>.feeds.<feed>] to ~/.cabildo/config.toml")
        return 0
    with closing(store.connect()) as conn:
        now = time.time()
        for feed in found.values():
            row = feeds.holder(conn, feed)
            waiting = feeds.pending(conn, feed)
            last, today = (
                feeds.last_digests(conn, row["session_id"], feed, now) if row else (0.0, 0)
            )
            who = store.display_name(row) if row else "nobody holds it"
            ago = f"{(now - last) / 3600:.1f} h ago" if last else "never"
            print(
                f"{feed.project}/{feed.name}  role {feed.role} ({who})  kind {feed.kind}  "
                f"waiting {sum(e.count for e in waiting)}  last digest {ago}  today {today}"
            )
    return 0


def cmd_usage(args) -> int:
    """Print the token use of the last days, or its estimated dollars for each role or project."""
    from . import usage

    argv = ["--days", str(args.days), "--budget", str(args.budget)]
    if args.by:
        argv += ["--by", args.by]
    return usage.main(argv)


def cmd_goal(args) -> int:
    """Give a role a goal, list the current goals, or drop one. A person sets goals here."""
    from . import context, goals

    cwd = os.path.abspath(args.cwd)
    project = context.git_project(cwd)[1]
    with closing(store.connect()) as conn:
        if args.goal_cmd == "set":
            try:
                found = goals.set_goal(
                    conn, project, args.role, args.outcome, args.done_when, cwd=cwd
                )
            except goals.GoalError as exc:
                print(f"cabildo: {exc}", file=sys.stderr)
                return 2
            print(f"goal #{found.id} for {found.role}: {found.outcome}")
            return 0
        if args.goal_cmd == "drop":
            found = goals.current(conn, project, args.role)
            if found is None:
                print(f"cabildo: {args.role} has no current goal", file=sys.stderr)
                return 1
            goals.close(conn, found.id, "dropped", args.reason)
            print(f"dropped goal #{found.id} of {found.role}")
            return 0
        rows = goals.listing(conn, "" if args.all else project, closed=args.closed)
    if not rows:
        print("no goals")
    for g in rows:
        print(f"#{g.id} {g.project}/{g.role} [{g.state}] {g.outcome}")
        print(f"     done when: {g.done_when}")
        if g.result:
            print(f"     result: {g.result}")
    return 0


def cmd_route(args) -> int:
    """Print the next step for a goal, chosen as you: every project is visible.

    It changes nothing. The plan names the tool call (``send`` or ``sibling_start``) that does it.
    """
    from . import knows, router

    goal = " ".join(args.goal)
    with closing(store.connect()) as conn:
        try:
            plan = router.route(conn, goal, home=None, visible=None)
        except knows.KnowsError as exc:
            print(f"cabildo: {exc}", file=sys.stderr)
            return 2
    if args.json:
        print(json.dumps(plan.as_dict()))
        return 0
    print(f"{plan.action}: {plan.reason}")
    if plan.next_call:
        print(json.dumps(plan.next_call, indent=2))
    else:
        print("candidates:")
    for c in plan.candidates[:5]:
        who = f" ({c.agent.name or c.agent.session_id[:8]} active)" if c.agent else ""
        print(f"  {c.project:<20} {c.score:5.1f}{who}")
    return 0 if plan.action != "ask" else 1


def cmd_hours(args) -> int:
    """Print how long, when and on what the human works, from the prompts they typed."""
    import datetime as dt

    from . import health, hours

    now = time.time()
    with store.connect() as conn:
        report = hours.collect(conn, max(1, args.days), now)
        wellbeing = health.collect(conn, report, now)
    if args.day:
        try:
            date = dt.date.fromisoformat(args.day)
        except ValueError:
            print(f"cabildo: --day must be YYYY-MM-DD, not {args.day!r}", file=sys.stderr)
            return 2
        print(hours.day_detail(report, date))
    elif args.json:
        import dataclasses

        extra = dataclasses.asdict(wellbeing)
        print(json.dumps({**hours.as_json(report), "health": extra}, default=str))
    else:
        print(hours.text(report))
        if more := health.text(wellbeing):
            print(more)
    return 0


def cmd_panel(args) -> int:
    """Serve the workspace's list and mode line as JSON lines."""
    from .workspace import panel

    return panel.run(os.path.abspath(args.cwd), args.scope, args.once)


def cmd_host(args) -> int:
    """Run the session host, or list, start, and hang up the sessions it owns."""
    from . import host, host_client

    if args.host_cmd in (None, "serve"):
        return host.serve_forever()
    try:
        if args.host_cmd == "list":
            for r in host_client.list_sessions():
                print(f"{r.id}  {r.pid:>7}  {r.cwd}  {' '.join(r.command)}")
        elif args.host_cmd == "new":
            command = args.command or ["claude"]
            record = host_client.start_session(
                command, cwd=os.path.abspath(args.cwd), group=args.group
            )
            print(record.id)
        elif args.host_cmd == "kill":
            host_client.kill_session(args.id)
        elif args.host_cmd == "stop":
            print(f"stopped; {host_client.stop_host(force=args.force)} session(s) ended")
    except host_client.ClientError as exc:
        print(f"cabildo host: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_attach(args) -> int:
    """Show a hosted session in this terminal."""
    from . import host_client

    if args.socket:
        os.environ["CABILDO_HOST_SOCKET"] = args.socket
    return host_client.attach(args.id, hold=args.hold)


def cmd_export(args) -> int:
    """``cabildo export``: write this setup, or one folder's conversations, as one stream."""
    from . import move

    setup, folder = move.Setup.current(), None
    if args.chdir:
        chdir = Path(args.chdir).expanduser()
        if not chdir.is_dir():
            print(f"cabildo export: no folder {chdir}", file=sys.stderr)
            return 2
        if move.is_setup_folder(chdir):
            setup = move.Setup.at(chdir)
        else:
            folder = chdir
    out = Path(args.file).expanduser() if args.file else None
    if out is None and sys.stdout.isatty():
        print(
            "cabildo export: the output is binary. Use --file FILE, > FILE or a pipe",
            file=sys.stderr,
        )
        return 2
    what = f"the conversations and history of {folder.resolve()}" if folder else str(setup.home)
    print(f"cabildo export: {what}", file=sys.stderr)
    partial = out.with_name(f"{out.name}.{os.getpid()}.tmp") if out else None
    try:
        if partial is None or out is None:
            done = move.export(setup, sys.stdout.buffer, folder=folder, with_keys=args.with_keys)
            sys.stdout.buffer.flush()
        else:
            with open(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as fh:
                done = move.export(setup, fh, folder=folder, with_keys=args.with_keys)
            os.replace(partial, out)
    except (move.MoveError, OSError, sqlite3.Error) as e:
        print(f"cabildo export: {e}", file=sys.stderr)
        return 2
    finally:
        if partial is not None:
            partial.unlink(missing_ok=True)
    for note in done.notes:
        print(f"  {note}", file=sys.stderr)
    print(f"  {done.files} file(s), {done.bytes / 1e6:.0f} MB before compression", file=sys.stderr)
    return 0


def cmd_import(args) -> int:
    """``cabildo import``: put the files of an export here, overwriting nothing without --force."""
    from . import move

    if not args.file and sys.stdin.isatty():
        print("cabildo import: give --file FILE, < FILE or a pipe", file=sys.stderr)
        return 2
    chdir = Path(args.chdir).expanduser() if args.chdir else None
    if chdir is not None and not chdir.is_dir():
        print(f"cabildo import: no folder {chdir} (make it first)", file=sys.stderr)
        return 2
    try:
        source = open(Path(args.file).expanduser(), "rb") if args.file else sys.stdin.buffer
        with source, move.reading(source) as stream:
            setup, folder = move.Setup.current(), None
            if stream.manifest.kind == "folder":
                folder = (chdir or Path.cwd()).resolve()
                was = stream.manifest.folder
                if chdir is None and folder == setup.home and was != stream.manifest.home:
                    print(
                        f"cabildo import: this export is one folder ({was}). Say where it goes: "
                        "cabildo --chdir DIR import",
                        file=sys.stderr,
                    )
                    return 2
                print(f"importing {was} into {folder}")
            else:
                if chdir is not None:
                    setup = move.Setup.at(chdir)
                print(f"importing the setup of {stream.manifest.home} into {setup.home}")
            done = move.receive(stream, setup, folder=folder, force=args.force)
    except (move.MoveError, OSError, sqlite3.Error) as e:
        print(f"cabildo import: {e}", file=sys.stderr)
        return 2
    for note in done.notes:
        print(f"  {note}")
    print(f"  {done.added} file(s) added, {done.same} already there, {done.replaced} replaced")
    if done.kept:
        print(f"  {len(done.kept)} file(s) differ and were not touched (--force replaces them):")
        for path in done.kept[:20]:
            print(f"    {path}")
        if len(done.kept) > 20:
            print(f"    ... and {len(done.kept) - 20} more")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    # bare `cabildo` and `cabildo workspace ...` open the workspace; textual loads only here
    if not argv or argv[0] == "workspace":
        from cabildo.workspace.app import main as workspace_main

        return workspace_main(argv[1:])
    p = argparse.ArgumentParser(prog="cabildo", description=(__doc__ or "").split("\n")[0])
    # `--version` fires during parsing and exits before the required-subcommand
    # check, so `cabildo --version` works without naming a subcommand.
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--chdir", help="export and import: the folder to take from or put into")
    sub = p.add_subparsers(dest="cmd", required=True)

    w = sub.add_parser("watch", help="chatroom on a tty; plain tail when piped")
    w.add_argument("-t", "--topic", help="channel your messages go to (tail: filter)")
    w.add_argument("-n", "--tail", type=int, default=50, help="backlog lines first")
    w.add_argument("--interval", type=float, default=1.0, help="poll seconds (tail mode)")
    w.add_argument("--no-input", action="store_true", help="plain tail even on a tty")
    w.add_argument(
        "--snapshot",
        action="store_true",
        help="render one frame of the TUI to plain text and exit (no terminal needed)",
    )
    w.add_argument("--rows", type=int, default=24, help="snapshot height (default: 24)")
    w.add_argument("--cols", type=int, default=100, help="snapshot width (default: 100)")
    w.set_defaults(fn=cmd_watch)

    s = sub.add_parser("say", help="post to the bus as @jorge")
    s.add_argument("text", nargs="+")
    s.add_argument("-t", "--topic", help="channel (default: general)")
    s.add_argument("--to", help="direct message: handle, id, or short id")
    s.add_argument("-u", "--urgent", action="store_true", help="blocks the recipient from idling")
    s.set_defaults(fn=cmd_say)

    lg = sub.add_parser("log", help="print recent messages and exit")
    lg.add_argument("-n", type=int, default=20)
    lg.add_argument("-t", "--topic")
    lg.set_defaults(fn=cmd_log)

    # Push delivery: the machine-readable feed the bundled mod polls.
    wh = sub.add_parser("whoami", help="the acting session's id + handle (JSON for the mod)")
    wh.add_argument("--json", action="store_true", help="machine-readable output")
    wh.set_defaults(fn=cmd_whoami)

    pl = sub.add_parser("pull", help="inbox messages with id > --after, oldest first (cursor feed)")
    pl.add_argument("--after", type=int, default=0, help="cursor: only messages with a greater id")
    pl.add_argument("--session", help="act as this session id (default: resolve from the pid walk)")
    pl.add_argument("--urgent-only", action="store_true", help="only urgent messages")
    pl.add_argument("--limit", type=int, default=50, help="max rows (default: 50)")
    pl.add_argument(
        "--preview-chars", type=int, default=200, help="body preview length (default: 200)"
    )
    pl.add_argument("--json", action="store_true", help="machine-readable output")
    pl.set_defaults(fn=cmd_pull)

    wt = sub.add_parser(
        "wait", help="block until the inbox has a message with id > --after, then print it (JSON)"
    )
    wt.add_argument("--after", type=int, default=0, help="cursor: only messages with a greater id")
    wt.add_argument("--session", help="act as this session id (default: resolve from the pid walk)")
    wt.add_argument("--urgent-only", action="store_true", help="only urgent messages")
    wt.add_argument("--limit", type=int, default=50, help="max rows (default: 50)")
    wt.add_argument(
        "--preview-chars", type=int, default=200, help="body preview length (default: 200)"
    )
    wt.add_argument(
        "--timeout", type=float, default=300.0, help="exit with no messages after this (s)"
    )
    wt.add_argument("--interval", type=float, default=0.25, help="data_version check interval (s)")
    wt.add_argument("--json", action="store_true", help="accepted for symmetry; output is JSON")
    wt.set_defaults(fn=cmd_wait)

    sd = sub.add_parser("send", help="post as the acting session (unlike `say`, which is @jorge)")
    sd.add_argument("text", nargs="+")
    sd.add_argument("--to", help="direct message: handle, id, or short id")
    sd.add_argument("-t", "--topic", help="channel instead of a DM")
    sd.add_argument("--session", help="act as this session id (default: resolve from the pid walk)")
    sd.add_argument("-u", "--urgent", action="store_true", help="blocks the recipient from idling")
    sd.add_argument("--json", action="store_true", help="machine-readable output")
    sd.add_argument("--wake", action="store_true", help="resume the recipient if it has ended")
    sd.set_defaults(fn=cmd_send)

    mr = sub.add_parser("mark-read", help="mark inbox messages read by id")
    mr.add_argument("--ids", help="comma-separated message ids")
    mr.add_argument("--all", action="store_true", help="mark every unread message read")
    mr.add_argument("--session", help="act as this session id (default: resolve from the pid walk)")
    mr.add_argument("--json", action="store_true", help="machine-readable output")
    mr.set_defaults(fn=cmd_mark_read)

    mt = sub.add_parser("meter", help="record a push-triggered event in hook_metrics (auditable)")
    mt.add_argument("--event", default="push_wake", help="event name (default: push_wake)")
    mt.add_argument("--chars", type=int, default=0, help="chars injected into the woken turn")
    mt.add_argument("--session", help="act as this session id (default: resolve from the pid walk)")
    mt.add_argument("--json", action="store_true", help="machine-readable output")
    mt.add_argument("--ids", help="the message ids that started the turn, comma-separated")
    mt.set_defaults(fn=cmd_meter)

    wk = sub.add_parser("wakes", help="turns cabildo started, per day and cause")
    wk.add_argument("--days", type=int, default=7, help="how far back (default: 7)")
    wk.add_argument("--json", action="store_true", help="as data, for another program")
    wk.set_defaults(fn=cmd_wakes)

    ins = sub.add_parser(
        "install", help="wire cabildo into Claude Code: MCP server, hooks and the push mod"
    )
    ins.add_argument(
        "--client",
        choices=("claude", "codex", "opencode", "duo", "both", "all"),
        default="claude",
        help="which client(s) to wire (default: claude)",
    )
    ins.add_argument(
        "--print",
        dest="print_only",
        action="store_true",
        help="show what would be done and change nothing",
    )
    ins.set_defaults(fn=cmd_install)

    pg = sub.add_parser(
        "plugin", help="install the bundled Claude Code mod (push delivery) via `claude plugin`"
    )
    pg.add_argument("--remove", action="store_true", help="uninstall the mod instead of installing")
    pg.add_argument(
        "--scope",
        choices=("user", "project", "local"),
        default="user",
        help="install scope (default: user — every session on this machine)",
    )
    pg.add_argument(
        "--print",
        dest="print_only",
        action="store_true",
        help="show the commands and change nothing",
    )
    pg.set_defaults(fn=cmd_plugin)

    se = sub.add_parser(
        "sessions",
        help="your Claude sessions in this project, with titles, to find & resume a lost one",
    )
    se.add_argument("-a", "--all", action="store_true", help="every project, not just this one")
    se.add_argument("-n", "--limit", type=int, default=20, help="max sessions to show")
    se.set_defaults(fn=cmd_sessions)
    se_sub = se.add_subparsers(dest="sessions_cmd")
    for name, help_ in (
        ("list", "sessions of this folder and its subfolders, with tags"),
        ("tag", "add or remove tags"),
        ("rename", "give a session your own name (blank removes it)"),
        ("read", "print the user and assistant text"),
        ("trash", "move to the workspace trash (needs a session made from them)"),
    ):
        sp = se_sub.add_parser(name, help=help_)
        sp.add_argument("--dir", default=".", help="project folder (default: here)")
        sp.add_argument("--all", action="store_true", help="every folder, not only --dir")
        sp.add_argument("-t", "--tag", help="select by tag")
        if name == "list":
            sp.add_argument(
                "-q",
                "--query",
                help="match title, label, first prompt, robot name, @handle, session id",
            )
            sp.add_argument("-c", "--contains", help="match any user or assistant text")
        elif name == "rename":
            sp.add_argument("id", help="session id or 8-char prefix")
            sp.add_argument("title", nargs="*", help="the new name; none removes it")
        else:
            sp.add_argument("ids", nargs="*", help="session ids or 8-char prefixes")
        if name == "tag":
            sp.add_argument("--add", action="append", default=[], help="tag to add")
            sp.add_argument("--remove", action="append", default=[], help="tag to remove")
        if name == "trash":
            sp.add_argument("--force", action="store_true", help="skip the made-from check")
        sp.set_defaults(fn=cmd_session_ops)

    clip = sub.add_parser("clip", help="copy text to the clipboard (Linux and macOS)")
    clip.add_argument("text", nargs="*", help="the text (default: read stdin)")
    clip.set_defaults(fn=cmd_clip)

    jp = sub.add_parser(
        "jupyter",
        help="Jupyter runners: start one in a directory, run cells on it, open it in a browser",
    )
    jp.add_argument(
        "action",
        nargs="?",
        default="status",
        choices=[
            "status",
            "start",
            "stop",
            "pause",
            "resume",
            "restart",
            "interrupt",
            "open",
            "cells",
            "run",
        ],
        help="status (default), start, stop, pause or resume (stop it using the CPU), "
        "restart or interrupt its kernel, open (in your browser), cells (list a notebook's) or "
        "run (one cell)",
    )
    jp.add_argument("name", nargs="?", help="the runner's name (a-z 0-9 _ -)")
    jp.add_argument(
        "code",
        nargs="?",
        help="run: the code (default: read stdin). open: a notebook path in the runner's directory",
    )
    jp.add_argument(
        "--print", dest="print_only", action="store_true", help="open: only print the link"
    )
    jp.add_argument("--cwd", help="start: the directory the runner works in (default: here)")
    jp.add_argument("--notebook", help="run, restart, interrupt: a .ipynb path (its kernel)")
    jp.add_argument("--timeout", type=float, default=30.0, help="run: seconds to wait (30)")
    jp.set_defaults(fn=cmd_jupyter)

    gw = sub.add_parser(
        "gateway",
        help="a local gateway for Claude Code: fails over between your subscription and API keys",
    )
    gw.add_argument(
        "action",
        nargs="?",
        default="serve",
        choices=["serve", "status", "use", "enable", "disable"],
        help="serve (foreground, for debugging), status, use, enable or disable "
        "(point every Claude Code session at the gateway, or stop)",
    )
    gw.add_argument("name", nargs="?", help="use: the upstream to try first, or auto")
    gw.add_argument(
        "--for", dest="duration", default="2h", help="use: how long (30m, 2h, 1d; default: 2h)"
    )
    gw.add_argument("--port", type=int, help="override [gateway] port")
    gw.add_argument(
        "--force", action="store_true", help="enable: write the setting although no gateway answers"
    )
    gw.set_defaults(fn=cmd_gateway)

    sg = sub.add_parser(
        "stats",
        help="sessions, plan limits, gateway, cost and intents: the workspace's mode line",
    )
    sg.add_argument("--json", action="store_true", help="as data, for another program")
    sg.add_argument("--cwd", default=".", help="whose [workspace].spend setting applies")
    sg.set_defaults(fn=cmd_stats)

    us = sub.add_parser(
        "usage",
        help="token use of the last days; with --by, the estimated dollars of each role or project",
    )
    us.add_argument("--days", type=float, default=7.0, help="window to scan (default: 7)")
    us.add_argument("--by", choices=("role", "project"), help="dollars of each role or project")
    us.add_argument("--budget", type=float, default=0.0, help="weighted-token budget to forecast")
    us.set_defaults(fn=cmd_usage)

    hr = sub.add_parser(
        "hours",
        help="how long, until what time and on which projects you work, from your prompts",
    )
    hr.add_argument("--days", type=int, default=14, help="how many days to show (default: 14)")
    hr.add_argument("--day", help="the blocks of one day, YYYY-MM-DD")
    hr.add_argument("--json", action="store_true", help="as data, for another program")
    hr.set_defaults(fn=cmd_hours)

    gl = sub.add_parser("goal", help="what a role works on now: set, list or drop its goal")
    gl.add_argument("--cwd", default=".", help="a folder of the project (default: here)")
    gl.set_defaults(fn=cmd_goal, goal_cmd="list", all=False, closed=0)
    gl_sub = gl.add_subparsers(dest="goal_cmd")
    gl_set = gl_sub.add_parser("set", help="give a role a goal; an open goal it had is dropped")
    gl_set.add_argument("role", help="a role of [roles], such as pm or researcher:onebit")
    gl_set.add_argument("outcome", help="what the role should get done, in one line")
    gl_set.add_argument(
        "--done-when", required=True, help="how a reader can check it: a command, a test id, a fact"
    )
    gl_set.set_defaults(fn=cmd_goal)
    gl_list = gl_sub.add_parser("list", help="the current goals of this project")
    gl_list.add_argument("--all", action="store_true", help="every project")
    gl_list.add_argument("--closed", type=int, default=0, help="also the last N that ended")
    gl_list.set_defaults(fn=cmd_goal)
    gl_drop = gl_sub.add_parser("drop", help="end the current goal of a role without finishing it")
    gl_drop.add_argument("role")
    gl_drop.add_argument("--reason", default="", help="why it was dropped")
    gl_drop.set_defaults(fn=cmd_goal)

    fd = sub.add_parser("feed", help="events from outside (mail, logs, scripts) for a role")
    fd.set_defaults(fn=cmd_feed, feed_cmd="list")
    fd_sub = fd.add_subparsers(dest="feed_cmd")
    fd_sub.add_parser("list", help="each feed, who holds its role, and what waits").set_defaults(
        fn=cmd_feed
    )
    fd_post = fd_sub.add_parser("post", help="send events to a feed: one per line of stdin")
    fd_post.add_argument("name", help="the feed, as written in ~/.cabildo/config.toml")
    fd_post.add_argument("--project", help="the project of the feed (default: this folder's)")
    fd_post.add_argument("--whole", action="store_true", help="all of stdin is one event")
    fd_post.set_defaults(fn=cmd_feed)

    rt = sub.add_parser(
        "route",
        help="the next step for a goal: which agent gets it, or a new one in the project folder",
    )
    rt.add_argument("goal", nargs="+", help="the goal, in a few words")
    rt.add_argument("--json", action="store_true", help="as data, for another program")
    rt.set_defaults(fn=cmd_route)

    pa = sub.add_parser(
        "panel",
        help="the workspace's list and mode line as JSON lines, for the VS Code side bar",
    )
    pa.add_argument("--cwd", default=".", help="the directory the list is about")
    pa.add_argument("--scope", choices=("here", "subfolders", "all"), default="here")
    pa.add_argument("--once", action="store_true", help="print one frame and exit")
    pa.set_defaults(fn=cmd_panel)

    ho = sub.add_parser(
        "host",
        help="the process that owns Claude sessions in pseudo-terminals, so a viewer can close",
    )
    ho.set_defaults(fn=cmd_host, host_cmd=None)
    ho_sub = ho.add_subparsers(dest="host_cmd")
    ho_sub.add_parser("serve", help="run the host (the default)").set_defaults(fn=cmd_host)
    ho_sub.add_parser("list", help="the sessions it owns").set_defaults(fn=cmd_host)
    ho_new = ho_sub.add_parser("new", help="start a session in it and print its id")
    ho_new.add_argument("--cwd", default=".", help="where it starts (default: here)")
    ho_new.add_argument("--group", default="", help="the workspace group it joins")
    ho_new.add_argument("command", nargs="*", help="what to run (default: claude)")
    ho_new.set_defaults(fn=cmd_host)
    ho_stop = ho_sub.add_parser("stop", help="stop the host (refused while sessions run)")
    ho_stop.add_argument("--force", action="store_true", help="stop it and end its sessions")
    ho_stop.set_defaults(fn=cmd_host)
    ho_kill = ho_sub.add_parser("kill", help="hang a session up")
    ho_kill.add_argument("id")
    ho_kill.set_defaults(fn=cmd_host)

    at = sub.add_parser("attach", help="show a session the host owns in this terminal")
    at.add_argument("--socket", help="the host's socket (default: the one cabildo uses)")
    at.add_argument(
        "--hold",
        action="store_true",
        help="after a refusal or a lost connection, wait for Enter, then exit 0",
    )
    at.add_argument("id", help="the id `cabildo host list` prints")
    at.set_defaults(fn=cmd_attach)

    nm = sub.add_parser(
        "names",
        help="keep your session names (handles, roles, titles, tags) in a file that survives "
        "a lost machine",
    )
    nm.add_argument(
        "action",
        nargs="?",
        default="show",
        choices=["show", "export", "import"],
        help="show (default), export (write the file now), import (put the names back)",
    )
    nm.add_argument("--file", help="the names file (default: [names] file, else <home>/names.json)")
    nm.set_defaults(fn=cmd_names)

    for verb, fn, what in (
        ("export", cmd_export, "write your setup, conversations and history as one stream"),
        ("import", cmd_import, "read an export; overwrites nothing without --force"),
    ):
        mv = sub.add_parser(verb, help=what)
        mv.add_argument("--chdir", default=argparse.SUPPRESS, help="the folder")
        mv.add_argument(
            "--file", help=f"the export file (default: std{'out' if verb == 'export' else 'in'})"
        )
        if verb == "export":
            mv.add_argument("--with-keys", action="store_true", help="include keys and tokens")
        else:
            mv.add_argument("--force", action="store_true", help="replace what differs")
        mv.set_defaults(fn=fn)

    st = sub.add_parser(
        "stop", help="set the fleet's wind-down line (e.g. 'stop 23:00'); bare to show it"
    )
    st.add_argument("time", nargs="?", help="when you mean to stop: 23:00, 11pm, 23")
    st.add_argument(
        "--project", action="store_true", help="scope the line to this repo, not the whole fleet"
    )
    st.add_argument("--clear", action="store_true", help="stand the stop line down")
    st.add_argument(
        "--all", action="store_true", help="with --clear: clear every scope, not just this one"
    )
    st.set_defaults(fn=cmd_stop)

    mm = sub.add_parser("mem", help="this machine's RAM, attributed to the agents holding it")
    mm.add_argument("--loose", action="store_true", help="only what agents left behind")
    mm.add_argument("--min-mb", type=int, default=100, help="ignore processes below this")
    mm.add_argument("--top", type=int, default=12, help="how many processes to list")
    mm.set_defaults(fn=cmd_mem)

    ld = sub.add_parser("load", help="this machine's CPU, heat and power, attributed to agents")
    ld.add_argument("--window", type=float, default=1.5, help="seconds to measure over")
    ld.add_argument("--top", type=int, default=12, help="how many processes to list")
    ld.set_defaults(fn=cmd_load)

    cd = sub.add_parser(
        "code", help="a coding agent for a local model (OpenAI-compatible endpoint)"
    )
    cd.add_argument("task", nargs="?", help="one task, then exit; without it, start a chat")
    cd.add_argument("--base-url", default="http://localhost:8000/v1")
    cd.add_argument("--model", default="Qwen3-0.6B")
    cd.add_argument(
        "--escalate",
        nargs="?",
        const="claude-fable-5-2",
        metavar="MODEL",
        help="let the agent ask a Claude model hard questions (billed to ANTHROPIC_API_KEY)",
    )
    cd.add_argument("--max-escalations", type=int, default=3, help="cap on escalations per task")
    cd.set_defaults(fn=cmd_code)

    bw = sub.add_parser("browser", help="the browser agents use: status, reap, doctor")
    bw_sub = bw.add_subparsers(dest="browser_cmd", required=True)
    bw_sub.add_parser("status", help="servers, chrome processes, memory, saved login")
    bw_sub.add_parser("doctor", help="check the cabildo-browser entry: isolated, headed")
    bw_login = bw_sub.add_parser(
        "login", help="log into sites in a visible window, save for agents"
    )
    bw_login.add_argument(
        "--profile", help="browser profile directory (default: the one with the logins)"
    )
    bw_login.add_argument(
        "--channel", default="chrome", help="Chrome channel to open (default: chrome)"
    )
    bw_login.add_argument(
        "--storage-state",
        help="where to save the logins (default: the --storage-state of the cabildo-browser "
        "entry, else ~/.claude/mcp-servers/playwright/storage-state.json)",
    )
    bw_serve = bw_sub.add_parser("serve", help="run the browser MCP server (stdio)")
    bw_serve.add_argument("--channel", default="chrome", help="Chrome channel (default: chrome)")
    bw_serve.add_argument(
        "--browser", help="same as --channel; for configs written for playwright-mcp"
    )
    bw_serve.add_argument("--storage-state", help="saved login file every browser starts from")
    bw_serve.add_argument("--output-dir", help="where screenshots and snapshots are saved")
    bw_serve.add_argument("--isolated", action="store_true", help="accepted; always on")
    bw_serve.add_argument("--headless", action="store_true", help="refused: the browser is visible")
    bw_serve.add_argument("--user-data-dir", help="refused: browsers are isolated")
    bw_serve.add_argument(
        "--size",
        default="",
        metavar="PRESET|WxH",
        help=(
            "window size at launch: a preset name (run 'cabildo browser sizes' for the list) "
            "or WIDTHxHEIGHT (for example 1280x800). Default: 1280x800."
        ),
    )
    own = bw_serve.add_mutually_exclusive_group()
    own.add_argument(
        "--chrome",
        dest="own",
        action="store_const",
        const="chrome",
        help="drive your own Chrome through the cabildo extension; start no browser",
    )
    own.add_argument(
        "--firefox",
        dest="own",
        action="store_const",
        const="firefox",
        help="drive your own Firefox through the cabildo extension; start no browser",
    )
    bw_ext = bw_sub.add_parser(
        "extension", help="the browser extension that lets agents use tabs of your browser"
    )
    ext_sub = bw_ext.add_subparsers(dest="extension_cmd", required=True)
    ext_sub.add_parser("install", help="write the extension and register it with your browsers")
    ext_sub.add_parser("status", help="whether it is installed and connected")
    host = ext_sub.add_parser("host", help="what the browser starts; not for people")
    host.add_argument("--firefox", action="store_true", help=argparse.SUPPRESS)
    host.add_argument("browser_args", nargs="*", help=argparse.SUPPRESS)
    bw_sub.add_parser("sizes", help="list standard screen size presets for --size")
    bw_reap = bw_sub.add_parser("reap", help="stop browser processes whose session is gone")
    bw_reap.add_argument("--all", action="store_true", help="every server, live sessions too")
    bw_reap.add_argument(
        "--include-mine", action="store_true", help="with --all: also this session's own server"
    )
    bw_reap.add_argument(
        "--dry-run", action="store_true", help="list what would stop, stop nothing"
    )
    bw.set_defaults(fn=cmd_browser)

    co = sub.add_parser(
        "cost", help="what running cabildo costs: injected context, hook latency, tool traffic"
    )
    co.add_argument(
        "-d", "--days", type=float, default=0, help="only the last N days (default: all time)"
    )
    co.add_argument("--session", help="scope to one session id")
    co.add_argument("--rate", type=float, help="€ per 1M tokens, for a rough € estimate")
    co.set_defaults(fn=cmd_cost)

    pr = sub.add_parser(
        "pair",
        help="pair with another machine on the LAN: no PIN prints one, a PIN joins",
    )
    pr.add_argument("pin", nargs="?", help="the 6-digit PIN shown on the other machine")
    pr.add_argument("--host", help="the other machine's address, when mDNS finds nothing")
    pr.add_argument("--port", type=int, default=0, help="the other machine's port, with --host")
    pr.add_argument("--wait", type=float, default=90.0, help="seconds to wait for the daemon")
    pr.set_defaults(fn=cmd_pair)

    wn = sub.add_parser("wan", help="show the WAN peers the daemon syncs with")
    wn.set_defaults(fn=cmd_wan)

    mc = sub.add_parser(
        "machines",
        help="list the laptops this one syncs with, what each receives, and remove one",
    )
    mc.add_argument("--json", action="store_true", help="as data, for another program")
    mc.set_defaults(fn=cmd_machines, machines_cmd="list")
    mc_sub = mc.add_subparsers(dest="machines_cmd")
    mc_rev = mc_sub.add_parser(
        "revoke", help="remove a laptop here and, over SSH, remove this laptop there"
    )
    mc_rev.add_argument("laptop", help="its host name, address or node id (see `cabildo machines`)")
    mc_rev.add_argument("--ssh", default="", help="SSH address of the laptop, when none is stored")
    mc_rev.add_argument(
        "--remote-cmd", default="cabildo", help="the cabildo command on that laptop"
    )
    mc_rev.set_defaults(fn=cmd_machines, json=False)
    mc_share = mc_sub.add_parser(
        "share", help="choose the projects this laptop sends to one laptop, besides its own"
    )
    mc_share.add_argument("laptop", help="its host name, address or node id")
    mc_share.add_argument("projects", nargs="*", help="project names; none with --default")
    mc_share.add_argument(
        "--default", action="store_true", help="use the [lan] share of this laptop again"
    )
    mc_share.set_defaults(fn=cmd_machines, json=False)
    # Run by `cabildo connect` and `cabildo machines revoke` on the other laptop over SSH.
    mc_forget = mc_sub.add_parser("forget", help=argparse.SUPPRESS)
    mc_forget.add_argument("node")
    mc_forget.set_defaults(fn=cmd_machines, json=False)
    for hidden in ("identity", "accept", "probe"):
        mc_sub.add_parser(hidden, help=argparse.SUPPRESS).set_defaults(fn=cmd_machines, json=False)

    cn = sub.add_parser(
        "connect",
        help="connect this laptop and others to each other over SSH: no PIN, no mDNS",
    )
    cn.add_argument("laptops", nargs="+", metavar="HOST", help="SSH address of each other laptop")
    cn.add_argument(
        "--share",
        default=None,
        metavar="PROJECTS",
        help="projects each laptop sends to the others, comma separated (default: [lan] share)",
    )
    cn.add_argument(
        "--address",
        action="append",
        default=[],
        metavar="HOST=IP",
        help="the IP the others use for HOST, when the first guess is wrong",
    )
    cn.add_argument("--remote-cmd", default="cabildo", help="the cabildo command on the others")
    cn.set_defaults(fn=cmd_connect)

    pr = sub.add_parser(
        "project", help="list projects and set their dials: cloud uplink + local peer links"
    )
    pr.add_argument("project", nargs="?", help="project to inspect or configure")
    pr.add_argument(
        "--uplink",
        choices=cloud_uplink_levels(),
        help="how much reaches the cloud (none<presence<messages<content)",
    )
    pr.add_argument(
        "--link", metavar="OTHER", help="let this project and OTHER see each other on the bus"
    )
    pr.add_argument("--unlink", metavar="OTHER", help="undo a --link")
    pr.add_argument(
        "--default",
        choices=cloud_uplink_levels(),
        help="set the default uplink for projects not listed",
    )
    pr.set_defaults(fn=cmd_project)

    ad = sub.add_parser(
        "add", help="put a folder on the bus: pin its project name + wire its .mcp.json"
    )
    ad.add_argument("path", nargs="?", default=".", help="folder (default: cwd)")
    ad.add_argument(
        "-p",
        "--project",
        metavar="NAME",
        help="project name to pin this folder to (default: repo dir name)",
    )
    ad.add_argument(
        "--uplink",
        choices=cloud_uplink_levels(),
        help="how much of it reaches the cloud (default: your default_uplink)",
    )
    ad.add_argument(
        "--link", metavar="OTHER", help="also let this project and OTHER see each other on the bus"
    )
    ad.add_argument(
        "--exact",
        action="store_true",
        help="register the given folder itself, not the git repo containing it",
    )
    ad.add_argument(
        "--no-mcp", action="store_true", help="pin the name only; don't touch .mcp.json"
    )
    ad.add_argument(
        "--remove",
        action="store_true",
        help="undo: unpin the folder and drop cabildo from its .mcp.json",
    )
    ad.add_argument(
        "--print",
        dest="print_only",
        action="store_true",
        help="show what would be written, change nothing",
    )
    ad.set_defaults(fn=cmd_add)

    cx = sub.add_parser(
        "codex", help="wire Codex onto the same bus (codex mcp add, or print the config block)"
    )
    cx.add_argument("path", nargs="?", default=".", help="folder to derive the project name from")
    cx.add_argument(
        "-p", "--project", metavar="NAME", help="project name to pin (default: repo dir name)"
    )
    cx.add_argument(
        "--print",
        dest="print_only",
        action="store_true",
        help="show what would be done, change nothing",
    )
    cx.add_argument("--remove", action="store_true", help="undo: drop cabildo from Codex's config")
    cx.set_defaults(fn=cmd_codex)

    oc = sub.add_parser(
        "opencode",
        help="wire opencode onto the same bus (edits opencode.json)",
    )
    oc.add_argument("path", nargs="?", default=".", help="folder to derive the project name from")
    oc.add_argument(
        "-p", "--project", metavar="NAME", help="project name to pin (default: repo dir name)"
    )
    oc.add_argument(
        "--print",
        dest="print_only",
        action="store_true",
        help="show what would be done, change nothing",
    )
    oc.add_argument(
        "--remove", action="store_true", help="undo: drop cabildo from opencode's config"
    )
    oc.set_defaults(fn=cmd_opencode)

    du = sub.add_parser(
        "duo",
        help="wire the GitLab Duo CLI onto the same bus (edits Duo's mcp.json)",
    )
    du.add_argument("path", nargs="?", default=".", help="folder to derive the project name from")
    du.add_argument(
        "-p", "--project", metavar="NAME", help="project name to pin (default: repo dir name)"
    )
    du.add_argument(
        "--print",
        dest="print_only",
        action="store_true",
        help="show what would be done, change nothing",
    )
    du.add_argument("--remove", action="store_true", help="undo: drop cabildo from Duo's config")
    du.set_defaults(fn=cmd_duo)

    mn = sub.add_parser(
        "minutes", help="the day's conversation minutas for a project (from transcripts)"
    )
    mn.add_argument("-p", "--project", help="project name (default: this repo)")
    mn.add_argument("--date", help="YYYY-MM-DD (default: today)")
    mn.add_argument(
        "--write",
        action="store_true",
        help="write to <cabildo home>/minutes/<project>/<date>.md instead of printing",
    )
    mn.set_defaults(fn=cmd_minutes)

    mg = sub.add_parser("messages", help="recorded conversation turns from the bus DB")
    mg.add_argument("-p", "--project", help="project name (default: this repo)")
    mg.add_argument("--all", action="store_true", help="all projects, not just this repo")
    mg.add_argument("--session", help="only this session id")
    mg.add_argument("--role", choices=["user", "assistant"], help="only this role")
    mg.add_argument("--grep", help="substring to match in the message body")
    mg.add_argument("--since", type=float, default=0.0, help="only the last N hours")
    mg.add_argument("--limit", type=int, default=50, help="max rows (default 50)")
    mg.add_argument(
        "--import",
        dest="import_all",
        action="store_true",
        help="record every transcript on disk and in the workspace trash, then exit",
    )
    mg.set_defaults(fn=cmd_messages)

    ci_p = sub.add_parser("ci", help="GitLab CI of this repo: status, run, play, retry")
    ci_p.add_argument(
        "what",
        choices=["status", "run", "play", "retry"],
        help="status: jobs of the pipeline (exit 0 passed, 1 failed, 2 running, 3 none); "
        "run: start a pipeline; play: start a manual job; retry: rerun a job",
    )
    ci_p.add_argument(
        "job", nargs="?", help="play/retry: job name or id; run on GitHub: the workflow file"
    )
    ci_p.add_argument("--ref", help="branch or tag (default: the pipeline of HEAD)")
    ci_p.add_argument("--id", type=int, help="pipeline id")
    ci_p.add_argument("--json", action="store_true", help="print JSON instead of lines")
    ci_p.set_defaults(fn=cmd_ci)

    fr = sub.add_parser("friction", help="turns where you corrected or complained about the tools")
    fr.add_argument("what", choices=["scan", "report"], help="scan new turns, or show the report")
    fr.add_argument("--days", type=float, default=30.0, help="only the last N days (default 30)")
    fr.add_argument("--limit", type=int, default=2000, help="scan: max turns to classify")
    fr.set_defaults(fn=cmd_friction)

    im = sub.add_parser("improve", help="proposals to change the setup, written from friction")
    im.add_argument(
        "what",
        choices=["propose", "daily", "list"],
        help="propose: write and review; daily: scan friction, then propose; list",
    )
    im.add_argument("--days", type=float, default=30.0, help="friction from the last N days")
    im.add_argument("--top", type=int, default=5, help="propose: at most N proposals")
    im.set_defaults(fn=cmd_improve)

    nt = sub.add_parser(
        "notes", help="session loose ends (issue #34), added by agents via note_add"
    )
    nt.add_argument(
        "--session", help="whose notes (default: resolve this session like the git hook)"
    )
    nt.add_argument("--all", action="store_true", help="every session's notes, not just one")
    nt.add_argument(
        "--state",
        choices=["open", "done", "parked", ""],
        default="open",
        help="filter by state (default open; '' for all)",
    )
    nt.add_argument(
        "--type",
        choices=list(store.NOTE_TYPES),
        help="filter by type (topic/need/bug/idea/unfinished)",
    )
    nt.add_argument("--limit", type=int, default=50, help="max rows (default 50)")
    nt.add_argument(
        "--add", metavar="TEXT", help="write a note for --session with no model call (source=human)"
    )
    nt.add_argument("--done", type=int, metavar="ID", help="mark note ID done and exit")
    nt.add_argument("--park", type=int, metavar="ID", help="mark note ID parked and exit")
    nt.add_argument("--ref", help="with --park: where it went (issue name, MR, ticket)")
    nt.set_defaults(fn=cmd_notes)

    it = sub.add_parser("intent", help="manage intents in the queue")
    it.add_argument("what", choices=["bump"], help="bump: raise the priority of a pending intent")
    it.add_argument("id", type=int, help="intent id")
    it.add_argument(
        "--priority",
        choices=["urgent", "high", "normal", "low"],
        default="high",
        help="new priority (default high)",
    )
    it.set_defaults(fn=cmd_intent)

    qu = sub.add_parser("queue", help="show pending and running intents with position")
    qu.add_argument("--limit", type=int, default=50, help="max rows per status (default 50)")
    qu.set_defaults(fn=cmd_queue)

    sv = sub.add_parser("service", help="run the daemon (and the gateway in it) as a service")
    sv.add_argument(
        "action",
        nargs="?",
        default="status",
        choices=["install", "status", "logs", "start", "stop", "restart", "reload", "uninstall"],
        help="default: status",
    )
    sv.add_argument(
        "--allow-push", action="store_true", help="let the daemon actually push (default: dry run)"
    )
    sv.add_argument(
        "--allow-spawn",
        action="store_true",
        help="let the daemon actually launch agents (default: dry run)",
    )
    sv.add_argument("--max-agents", type=int, default=3, help="concurrent spawned agents")
    sv.add_argument("--max-depth", type=int, default=2, help="how deep spawn chains may go")
    sv.add_argument(
        "--budget",
        type=float,
        default=0.0,
        help="weighted-token ceiling over --budget-days (0 = no throttle)",
    )
    sv.add_argument("--budget-days", type=float, default=7.0, help="window for --budget")
    sv.add_argument(
        "--max-intent-age",
        type=float,
        default=2.0,
        help="hours a queued intent may wait before the daemon refuses "
        "it as stale instead of running it (0 disables)",
    )
    sv.add_argument(
        "--no-notify",
        action="store_true",
        help="don't pop desktop notifications for messages addressed to you",
    )
    sv.add_argument(
        "--save-messages",
        action="store_true",
        help="record conversation turns into the bus DB for projects that set "
        "[record] messages = true (text stays local, never uplinked)",
    )
    sv.add_argument(
        "--linger",
        action="store_true",
        help="keep the services running after you log out (loginctl enable-linger)",
    )
    sv.add_argument(
        "--no-start", action="store_true", help="install: enable at login but don't start now"
    )
    sv.add_argument(
        "--force", action="store_true", help="replace (or remove) a unit file cabildo didn't write"
    )
    sv.add_argument("-n", "--lines", type=int, default=40, help="logs: how many lines")
    sv.add_argument("-f", "--follow", action="store_true", help="logs: keep streaming")
    sv.add_argument(
        "--print",
        dest="print_only",
        action="store_true",
        help="install: print the unit files instead of writing them",
    )
    sv.set_defaults(fn=cmd_service)

    vw = sub.add_parser("viewer", help="read-only web view of the local bus on localhost")
    vw.add_argument("--host", default="127.0.0.1", help="bind address (default: 127.0.0.1)")
    vw.add_argument("--port", type=int, default=8787, help="port (default: 8787)")
    vw.add_argument("--open", action="store_true", help="open a browser tab")
    vw.set_defaults(fn=cmd_viewer)

    dr = sub.add_parser(
        "doctor", help="verify the install (hooks, MCP, DB, daemon) and flag platform gaps"
    )
    dr.set_defaults(fn=cmd_doctor)

    ra = sub.add_parser(
        "restart-all",
        help="restart every idle hosted session on the same conversation, so it reads the new MCP tools",
    )
    ra.add_argument("--list", action="store_true", help="only show the three lists")
    ra.add_argument(
        "--wait",
        type=float,
        default=0.0,
        metavar="MINUTES",
        help="try the busy sessions again until they are idle, at most this long",
    )
    ra.set_defaults(fn=cmd_restart_all)

    cr = sub.add_parser("cron", help="scheduled prompts that /loop and CronCreate store in cabildo")
    cr.add_argument("--session", help="act as this session id (default: resolve from the pid walk)")
    cr.add_argument("--json", action="store_true", help="machine-readable output")
    cr.add_argument("--all", action="store_true", help="list: every session's crons")
    cr.set_defaults(fn=cmd_cron, cron_cmd=None)
    cr_sub = cr.add_subparsers(dest="cron_cmd")

    def _cron_common(p: argparse.ArgumentParser) -> None:
        # Repeated on each verb so `cabildo cron add --session=X` parses too.
        p.add_argument("--session", default=argparse.SUPPRESS, help="act as this session id")
        p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="JSON")

    c_list = cr_sub.add_parser("list", help="this session's crons (--all: every session)")
    _cron_common(c_list)
    c_list.add_argument("--all", action="store_true", default=argparse.SUPPRESS)
    c_add = cr_sub.add_parser("add", help="add a cron job: --cron 'M H DoM Mon DoW' -- PROMPT")
    _cron_common(c_add)
    c_add.add_argument("--cron", required=True, help="5-field cron expression, local time")
    c_add.add_argument("--once", action="store_true", help="fire once, then delete")
    c_add.add_argument("prompt", nargs="+")
    c_wk = cr_sub.add_parser("wakeup", help="add a one-shot wakeup: --delay SECONDS -- PROMPT")
    _cron_common(c_wk)
    c_wk.add_argument("--delay", type=float, required=True, help="seconds, clamped to 60-3600")
    c_wk.add_argument("--reason", help="why this delay (shown in cron list)")
    c_wk.add_argument("prompt", nargs="+")
    c_rm = cr_sub.add_parser("rm", help="delete a cron by id (cab-N)")
    _cron_common(c_rm)
    c_rm.add_argument("id")
    c_stop = cr_sub.add_parser("stop-wakeups", help="cancel this session's pending wakeups")
    _cron_common(c_stop)
    c_due = cr_sub.add_parser("due", help="claim this session's due jobs (JSON, for the mod)")
    _cron_common(c_due)
    c_mv = cr_sub.add_parser("move", help="give another session's crons to this one (/clear)")
    _cron_common(c_mv)
    c_mv.add_argument("--from", dest="from_session", required=True, help="the old session id")

    mc = sub.add_parser("mcp", help="run the MCP server on stdio (same as cabildo-mcp)")
    mc.set_defaults(fn=cmd_mcp)

    gh = sub.add_parser(
        "githook",
        help="enforce the git guards from a git pre-commit/pre-push hook (plain-git users)",
    )
    gh.add_argument("event", choices=sorted(_GITHOOK_COMMANDS))
    gh.set_defaults(fn=cmd_githook)

    gd = sub.add_parser("guard", help="wire the git-hook guard into this repo (opt-in, plain git)")
    gdsub = gd.add_subparsers(dest="guard_cmd", required=True)
    gdi = gdsub.add_parser("install", help="add cabildo to this repo's pre-commit/pre-push hooks")
    gdi.add_argument("--print", action="store_true", help="show what would change, write nothing")
    gdi.set_defaults(fn=cmd_guard_install)
    gdu = gdsub.add_parser("uninstall", help="remove cabildo from this repo's git hooks")
    gdu.set_defaults(fn=cmd_guard_uninstall)

    il = sub.add_parser(
        "idle",
        help="state of every Claude session: working, waiting, idle, or done",
    )
    il.add_argument(
        "--stop",
        nargs="*",
        metavar="ID",
        help="send SIGTERM to stoppable sessions; list IDs to stop specific ones",
    )
    il.add_argument(
        "--done",
        action="store_true",
        help="with --stop and no IDs: stop every stoppable session",
    )
    il.set_defaults(fn=cmd_idle)

    pr = sub.add_parser(
        "peers",
        help="sessions on the bus: state, last seen, role, and name",
    )
    pr.add_argument("--all", action="store_true", help="include sessions from the last 24 hours")
    pr.set_defaults(fn=cmd_peers)

    args = p.parse_args(argv)
    if args.chdir and args.cmd not in ("export", "import"):
        p.error("--chdir applies to export and import")
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
