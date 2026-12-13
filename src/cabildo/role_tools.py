"""``role_tools``: a role offers tools to other roles, answered by a model or a program.

A tool is defined in the machine-wide ``~/.cabildo/config.toml`` (``config.RoleTool``). A session
calls it through the MCP tool ``role_tool``. The call becomes a row in ``tool_requests``, the
daemon runs it, and the caller gets the result: it waits about 50 seconds, then gets an id and
uses ``role_tool_wait``.

Only the model backend runs today: one stateless call (``modelcall``), no tools, the arguments
inside a fence with a random id. A tool with a ``command`` or with ``confirm`` is read and listed, and a call is
refused until it is served.

``set_role`` is self-declared, so ``callers`` is a filter and not a security boundary. The
controls that hold are the machine-only config, the daily caps (``per_day``, ``usd_per_day``), the
model having no tools, and a tool that sets ``confirm`` being refused until a person can be asked.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

from . import config, metrics, modelcall, store

MAX_RUNNING = 2  # calls the daemon runs at once
WAIT_SECONDS = 50.0  # how long ``role_tool`` blocks before it returns an id
POLL_SECONDS = 0.5
STALE_AFTER = 60.0  # seconds past a tool's timeout before a 'running' row is called dead
DAY = 86400.0


class Refused(Exception):
    """The call is not allowed or its arguments are wrong. The message says why."""


def _roles_of(conn: sqlite3.Connection, session_id: str) -> tuple[str, ...]:
    """The role names a session holds (``researcher:onebit`` counts as ``researcher``)."""
    return tuple(sorted({config.split_role(k)[0] for k in store.held_roles(conn, session_id)}))


def visible_to(conn: sqlite3.Connection, session_id: str) -> list[config.RoleTool]:
    """The tools this session may call: those of another role that name its role as a caller.

    A session with no role may call none. A role may not call its own tool. With empty
    ``callers`` any role of the project may call it.
    """
    row = store.get_session(conn, session_id)
    mine = _roles_of(conn, session_id)
    if row is None or not mine:
        return []
    out = []
    for tool in config.role_tools(row["project_name"]).values():
        if tool.role in mine and len(mine) == 1:
            continue
        if tool.callers and not set(mine) & set(tool.callers):
            continue
        out.append(tool)
    return sorted(out, key=lambda t: t.key)


def listing(tool: config.RoleTool) -> dict[str, Any]:
    """What ``role_tools`` says about one tool: enough to call it."""
    return {
        "tool": tool.key,
        "text": tool.text,
        "params": [
            {
                "name": p.name,
                "type": p.type,
                "text": p.text,
                "required": p.required,
                "max_chars": p.max_chars if p.type == "string" else None,
            }
            for p in tool.params
        ],
        "backend": "model" if isinstance(tool.backend, config.ModelBackend) else "command",
        "confirm": tool.confirm,
        "per_day": tool.per_day,
    }


def check_args(tool: config.RoleTool, args: dict[str, Any]) -> dict[str, Any]:
    """The arguments cast to the declared types.

    Raises:
        Refused: for an unknown argument, a missing required one, a value of the wrong type,
            or a string over ``max_chars``.
    """
    known = {p.name: p for p in tool.params}
    extra = sorted(set(args) - set(known))
    if extra:
        raise Refused(f"unknown argument(s) for {tool.key}: {', '.join(extra)}")
    out: dict[str, Any] = {}
    for p in tool.params:
        if p.name not in args:
            if p.required:
                raise Refused(f"{tool.key} needs the argument {p.name}")
            continue
        value = args[p.name]
        if p.type == "string":
            if not isinstance(value, str):
                raise Refused(f"{p.name} must be text")
            if len(value) > p.max_chars:
                raise Refused(f"{p.name} is {len(value)} characters; the limit is {p.max_chars}")
        elif p.type == "integer":
            if isinstance(value, bool) or not isinstance(value, int):
                raise Refused(f"{p.name} must be a whole number")
        elif p.type == "number":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise Refused(f"{p.name} must be a number")
        elif not isinstance(value, bool):
            raise Refused(f"{p.name} must be true or false")
        out[p.name] = value
    return out


def used_today(conn: sqlite3.Connection, tool: config.RoleTool, now: float) -> tuple[int, float]:
    """The calls and the dollars of a tool in the last 24 hours (refused calls do not count)."""
    row = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(usd), 0) AS usd FROM tool_requests "
        "WHERE role=? AND tool=? AND at>=? AND status<>'refused'",
        (tool.role, tool.name, now - DAY),
    ).fetchone()
    return int(row["n"]), float(row["usd"])


def submit(
    conn: sqlite3.Connection,
    session_id: str,
    role: str,
    name: str,
    args: dict[str, Any] | None,
    now: float | None = None,
) -> int:
    """Check a call and queue it. Returns the id of the row in ``tool_requests``.

    Raises:
        Refused: when the tool does not exist or the session may not call it, the arguments are
            wrong, the daily cap is reached, or the backend is not served yet.
    """
    when = time.time() if now is None else now
    row = store.get_session(conn, session_id)
    if row is None:
        raise Refused("you are not registered on the bus")
    key = f"{store.role_key(role)}.{name.strip().lower()}"
    allowed = {t.key: t for t in visible_to(conn, session_id)}
    tool = allowed.get(key)
    if tool is None:
        known = ", ".join(sorted(allowed)) or "none (you need a role, and a tool must name it)"
        raise Refused(f"no tool {key} for your role. You may call: {known}")
    clean = check_args(tool, args or {})
    if isinstance(tool.backend, config.CommandBackend):
        raise Refused(f"{key} is a command tool, and command tools are not served yet")
    if tool.confirm:
        raise Refused(f"{key} sets confirm, and asking a person first is not served yet")
    calls, usd = used_today(conn, tool, when)
    if calls >= tool.per_day:
        raise Refused(f"{key} reached its limit of {tool.per_day} calls in 24 hours")
    if usd >= tool.usd_per_day:
        raise Refused(f"{key} reached its limit of ${tool.usd_per_day:g} in 24 hours")
    text = json.dumps(clean, sort_keys=True, ensure_ascii=False)
    cur = conn.execute(
        "INSERT INTO tool_requests(guid, at, caller_session, caller_role, project, role, tool, "
        "backend, args, args_chars, args_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            uuid.uuid4().hex,
            when,
            session_id,
            ",".join(_roles_of(conn, session_id)),
            store.role_key(row["project_name"] or ""),
            tool.role,
            tool.name,
            "model",
            text,
            len(text),
            hashlib.sha1(text.encode(), usedforsecurity=False).hexdigest()[:16],
        ),
    )
    conn.commit()
    return int(cur.lastrowid or 0)


def render_prompt(tool: config.RoleTool, args: dict[str, Any], fence: str | None = None) -> str:
    """The prompt of a model tool: the template with each ``{param}`` replaced by its value
    inside a fence with a random id, so text in an argument cannot close the fence.
    """
    if not isinstance(tool.backend, config.ModelBackend):
        raise Refused(f"{tool.key} has no prompt: it is not a model tool")
    mark = fence or secrets.token_hex(4)
    prompt = tool.backend.prompt
    for name, value in args.items():
        block = f"\n-----BEGIN {name} {mark}-----\n{value}\n-----END {name} {mark}-----\n"
        prompt = prompt.replace("{" + name + "}", block)
    return prompt


def result_of(conn: sqlite3.Connection, request_id: int) -> dict[str, Any]:
    """What a caller is told about a request: its status and, when it ended, the result."""
    row = conn.execute("SELECT * FROM tool_requests WHERE id=?", (request_id,)).fetchone()
    if row is None:
        return {"ok": False, "error": f"no request {request_id}"}
    status = row["status"]
    out: dict[str, Any] = {"ok": status == "done", "id": request_id, "status": status}
    if status == "done":
        out["result"] = row["result"] or ""
        out["tokens"] = row["input_tokens"] + row["output_tokens"]
        if row["usd"] is not None:
            out["usd"] = round(row["usd"], 4)
    elif status in ("failed", "refused"):
        out["error"] = row["error"] or status
    return out


def finished(conn: sqlite3.Connection, request_id: int) -> bool:
    """Whether a request has ended (done, failed or refused)."""
    row = conn.execute("SELECT status FROM tool_requests WHERE id=?", (request_id,)).fetchone()
    return row is None or row["status"] in ("done", "failed", "refused")


def _end(conn: sqlite3.Connection, request_id: int, status: str, **fields: Any) -> None:
    sets = ", ".join(f"{k}=?" for k in fields)
    conn.execute(
        f"UPDATE tool_requests SET status=?, ended_at=?, args=NULL{', ' + sets if sets else ''} "
        "WHERE id=?",
        (status, time.time(), *fields.values(), request_id),
    )
    conn.commit()


def execute(
    conn: sqlite3.Connection,
    request_id: int,
    *,
    ask: Callable[..., modelcall.Reply] = modelcall.ask,
) -> None:
    """Run one claimed request and store its result. Never raises: a failure is a ``failed`` row."""
    row = conn.execute("SELECT * FROM tool_requests WHERE id=?", (request_id,)).fetchone()
    if row is None:
        return
    key = f"{row['role']}.{row['tool']}"
    tool = config.role_tools(row["project"]).get(key)
    try:
        if tool is None or not isinstance(tool.backend, config.ModelBackend):
            raise Refused(f"the tool {key} is not defined any more")
        calls, usd = used_today(conn, tool, time.time())
        if usd >= tool.usd_per_day:
            raise Refused(f"{key} reached its limit of ${tool.usd_per_day:g} in 24 hours")
        args = json.loads(row["args"] or "{}")
        reply = ask(render_prompt(tool, args), tool.backend.model, timeout=tool.timeout)
        text = reply.text[: tool.backend.max_output_chars]
        _end(
            conn,
            request_id,
            "done",
            result=text,
            result_chars=len(text),
            input_tokens=reply.input_tokens,
            output_tokens=reply.output_tokens,
            usd=reply.usd,
        )
        status = "done"
    except (Refused, modelcall.ModelError, ValueError) as exc:
        _end(conn, request_id, "failed", error=str(exc)[:300])
        status = "failed"
    metrics.event(
        "role_tool", key, session_id=row["caller_session"], project=row["project"], detail=status
    )


class Worker:
    """The daemon's runner of queued requests. ``tick`` never raises and never blocks.

    It marks a request 'running' before it starts a thread for it, so two daemons (a reload) do
    not run one request twice. At most ``MAX_RUNNING`` run at once.
    """

    def __init__(
        self,
        log: Callable[[str], None],
        ask: Callable[..., modelcall.Reply] = modelcall.ask,
        *,
        threaded: bool = True,
    ) -> None:
        self._log = log
        self._ask = ask
        self._threaded = threaded
        self._threads: list[threading.Thread] = []

    def tick(self, now: float | None = None) -> int:
        """Reap dead requests, then start queued ones. Returns how many were started."""
        when = time.time() if now is None else now
        try:
            conn = store.connect()
            try:
                self._reap(conn, when)
                self._threads = [t for t in self._threads if t.is_alive()]
                room = MAX_RUNNING - self._running(conn)
                started = 0
                for row in conn.execute(
                    "SELECT id FROM tool_requests WHERE status='queued' ORDER BY id LIMIT ?",
                    (max(room, 0),),
                ).fetchall():
                    if self._claim(conn, row["id"], when):
                        self._start(row["id"])
                        started += 1
                return started
            finally:
                conn.close()
        except Exception as exc:  # a bad request must not stop the daemon
            self._log(f"role tools: {type(exc).__name__}: {exc}")
            return 0

    @staticmethod
    def _running(conn: sqlite3.Connection) -> int:
        return int(
            conn.execute("SELECT COUNT(*) FROM tool_requests WHERE status='running'").fetchone()[0]
        )

    @staticmethod
    def _claim(conn: sqlite3.Connection, request_id: int, now: float) -> bool:
        cur = conn.execute(
            "UPDATE tool_requests SET status='running', started_at=? WHERE id=? AND status='queued'",
            (now, request_id),
        )
        conn.commit()
        return cur.rowcount == 1

    @staticmethod
    def _reap(conn: sqlite3.Connection, now: float) -> None:
        conn.execute(
            "UPDATE tool_requests SET status='failed', ended_at=?, args=NULL, "
            "error='the daemon stopped before the call finished' "
            "WHERE status='running' AND started_at < ?",
            (now, now - 600.0 - STALE_AFTER),
        )
        conn.commit()

    def _start(self, request_id: int) -> None:
        if not self._threaded:
            self._run(request_id)
            return
        thread = threading.Thread(target=self._run, args=(request_id,), daemon=True)
        self._threads.append(thread)
        thread.start()

    def _run(self, request_id: int) -> None:
        conn = store.connect()
        try:
            execute(conn, request_id, ask=self._ask)
            self._log(f"role tools: request {request_id} {result_of(conn, request_id)['status']}")
        finally:
            conn.close()
