"""Lets Playwright drive the person's Chrome through the cabildo extension.

Playwright's ``connect_over_cdp`` expects a browser's DevTools WebSocket. ``Relay`` is that
WebSocket, on a random local port and path, for one connection. It answers the browser-level
commands itself and sends the commands of a tab to the extension, over the socket of
``chrome_host``. The extension only reaches the tabs of its ``cabildo`` tab group, so those
are the only tabs Playwright sees. Each project has its own group and sees no other.

A DevTools command has no time limit here: a script may run long. The commands of the extension
itself (``Extension.quick``) have one, and ``Relay.stuck`` says which part has stopped answering
when a tool call of the server ran out of time (#69).
"""

from __future__ import annotations

import asyncio
import base64
import enum
import hashlib
import json
import secrets
import struct
from collections.abc import Coroutine
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cabildo.browser.chrome_host import CHROME, Flavor, socket_dir

_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_TEXT, _CLOSE, _PING, _PONG = 0x1, 0x8, 0x9, 0xA
_MAX_BYTES = 256 * 1024 * 1024  # a full-page screenshot is one message
_HELLO_SECONDS = 5.0
_QUICK_SECONDS = 10.0  # for a command the extension answers without the page
_PROBE_SECONDS = 3.0  # for each check that finds the part that is stuck
# Chrome answers it for a tab without asking the page's process.
_TAB_PROBE = "Target.getTargetInfo"
# Browser-level commands Playwright sends that need no action in the person's Chrome.
_IGNORED = frozenset({"Browser.setDownloadBehavior"})
NOT_CONNECTED = (
    "the cabildo extension is not connected. In Chrome, open the extension's popup: it says "
    "why. To install it, run `cabildo browser extension install`."
)


class ExtensionError(RuntimeError):
    """The extension is not reachable, or it refused a command."""


class Part(enum.Enum):
    """The part between the server and a page that stopped answering."""

    HOST = "host"  # the program Chrome starts for the extension, or its socket
    EXTENSION = "extension"  # the extension's worker in Chrome
    TAB = "tab"  # Chrome's debugger for one tab
    RENDERER = "renderer"  # the process that runs the page, or one of its frames
    NOTHING = "nothing"  # every part answers; the page did not do what the call waited for


@dataclass(frozen=True)
class Pending:
    """A command sent to the extension that has no answer yet."""

    command: str  # of the extension, such as ``cdp.send``
    method: str | None  # the DevTools method of a ``cdp.send``
    tab_id: int | None
    frame: bool  # sent to a frame in another process or a worker, not to the tab's page
    since: float  # the loop's clock

    def text(self, now: float) -> str:
        """The command and how long it has waited, for an error message."""
        where = " to a frame or worker of the page" if self.frame else ""
        return f"{self.method or self.command}, sent {now - self.since:.0f} s ago{where}"


@dataclass(frozen=True)
class Stuck:
    """Which part stopped answering, as far as the relay can tell, and what to do."""

    part: Part
    waiting: Pending | None = None  # the oldest DevTools command with no answer
    note: str = ""  # what the extension said about the tab, when it refused the check
    now: float = 0.0  # the loop's clock when it was checked

    def message(self) -> str:
        """One paragraph for the agent: the part, the evidence, and what to do next."""
        waiting = self.waiting
        asked = waiting.text(self.now) if waiting else "a command"
        tab = waiting.tab_id if waiting else None
        again = "cabildo left your Chrome; the next call connects again."
        if self.part is Part.HOST:
            return (
                "Stuck: the extension's host. Its connection to cabildo closed: Chrome closed, or "
                f"the extension was reloaded or switched off. {again} If that fails, open the "
                "extension's popup in Chrome: it says why."
            )
        if self.part is Part.EXTENSION:
            return (
                "Stuck: the extension. It did not answer a check from cabildo, so its worker or "
                f"the host that passes its messages has stopped. It still owes {asked}. {again} "
                "If that fails, press the reload button of the extension in chrome://extensions."
            )
        if self.part is Part.TAB:
            why = f" ({self.note})" if self.note else ""
            return (
                f"Stuck: Chrome's debugger for tab {tab}. It answered neither {asked}, nor a "
                f"check that needs no page{why}. The extension itself answers. {again} If that "
                "fails, close the tab and share the page again in a new one."
            )
        if self.part is Part.RENDERER:
            return (
                f"Stuck: the page in tab {tab}. It did not answer {asked}. The extension and "
                f"Chrome's debugger for the tab answer. {again} If that fails, look at the tab: "
                "close what Chrome shows over the page, or reload it."
            )
        return (
            "Nothing is stuck between cabildo and the page: the extension answers and no "
            f"DevTools command waits. The page did not do what the call waited for. {again}"
        )


@dataclass
class _Call:
    future: asyncio.Future[Any]
    pending: Pending


async def read_frame(reader: asyncio.StreamReader) -> tuple[int, bool, bytes]:
    """One WebSocket frame from a client: opcode, final flag, unmasked payload."""
    b0, b1 = await reader.readexactly(2)
    length = b1 & 0x7F
    if length == 126:
        (length,) = struct.unpack(">H", await reader.readexactly(2))
    elif length == 127:
        (length,) = struct.unpack(">Q", await reader.readexactly(8))
    if length > _MAX_BYTES:
        raise ConnectionError("frame too large")
    mask = await reader.readexactly(4) if b1 & 0x80 else b""
    data = await reader.readexactly(length)
    if mask and data:
        key = (mask * (length // 4 + 1))[:length]
        data = (int.from_bytes(data) ^ int.from_bytes(key)).to_bytes(length)
    return b0 & 0x0F, bool(b0 & 0x80), data


def server_frame(opcode: int, payload: bytes) -> bytes:
    """One final, unmasked WebSocket frame."""
    length = len(payload)
    if length < 126:
        head = bytes([0x80 | opcode, length])
    elif length < 1 << 16:
        head = bytes([0x80 | opcode, 126]) + struct.pack(">H", length)
    else:
        head = bytes([0x80 | opcode, 127]) + struct.pack(">Q", length)
    return head + payload


class Extension:
    """The connection to a running host, and through it to the extension."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer
        self._calls: dict[int, _Call] = {}
        self.quick_seconds = _QUICK_SECONDS
        self._next = 0
        self.events: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()
        self._task = asyncio.create_task(self._read())

    @classmethod
    async def connect(
        cls,
        name: str,
        directory: Path | None = None,
        flavor: Flavor = CHROME,
        missing: str = NOT_CONNECTED,
        project: str | None = None,
    ) -> Extension:
        """Connect to the running host.

        Raises:
            ExtensionError: no host runs, it is in use, or several Chromes are connected, so
                which one the person means is not known.
        """
        live: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = []
        for path in (directory or socket_dir(flavor)).glob("host-*.sock"):
            try:
                live.append(await asyncio.open_unix_connection(str(path), limit=_MAX_BYTES))
            except ConnectionRefusedError:
                path.unlink(missing_ok=True)  # its host is gone
            except OSError:
                continue
        if len(live) != 1:
            for _, writer in live:
                writer.close()
            if not live:
                raise ExtensionError(missing)
            raise ExtensionError(
                f"the extension is connected in {len(live)} {flavor.plural} or profiles. Turn its "
                "switch off in all but the one agents may use."
            )
        reader, writer = live[0]
        writer.write(json.dumps({"name": name, "project": project}).encode() + b"\n")
        try:
            reply = json.loads(await asyncio.wait_for(reader.readline(), _HELLO_SECONDS) or b"{}")
        except (TimeoutError, OSError, ValueError):
            reply = {}
        if reply.get("type") == "welcome":
            return cls(reader, writer)
        writer.close()
        raise ExtensionError(reply.get("reason", missing))

    async def _read(self) -> None:
        try:
            while line := await self._reader.readline():
                message = json.loads(line)
                if message["type"] == "event":
                    self.events.put_nowait((message["method"], message.get("params", {})))
                    continue
                call = self._calls.pop(message["id"], None)
                if call is None or call.future.done():
                    continue
                future = call.future
                if message["type"] == "error":
                    future.set_exception(ExtensionError(message["error"]))
                else:
                    future.set_result(message.get("result"))
        finally:
            gone = ExtensionError("the connection to the extension closed")
            for call in self._calls.values():
                if not call.future.done():
                    call.future.set_exception(gone)
            self._calls.clear()
            self.events.put_nowait(None)

    @property
    def closed(self) -> bool:
        """True when the host closed the connection, or ``close`` was called."""
        return self._task.done()

    def waiting(self) -> Pending | None:
        """The oldest DevTools command with no answer yet."""
        sent = [c.pending for c in self._calls.values() if c.pending.command == "cdp.send"]
        return min(sent, key=lambda p: p.since, default=None)

    async def call(self, command: str, /, **params: Any) -> Any:
        """The result of one command of the extension. It waits with no time limit.

        Raises:
            ExtensionError: it refused, or the connection closed.
        """
        if self._task.done():
            raise ExtensionError("the connection to the extension closed")
        self._next += 1
        call_id = self._next
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        method, tab_id = params.get("method"), params.get("tabId")
        self._calls[call_id] = _Call(
            future,
            Pending(
                command,
                method if isinstance(method, str) else None,
                tab_id if isinstance(tab_id, int) else None,
                bool(params.get("sessionId")),
                loop.time(),
            ),
        )
        self._writer.write(
            json.dumps({"id": call_id, "method": command, "params": params}).encode() + b"\n"
        )
        try:
            return await future
        finally:
            self._calls.pop(call_id, None)  # the caller gave up: it is no longer owed

    async def quick(self, command: str, /, **params: Any) -> Any:
        """The result of a command that needs no page, such as ``tabs.list`` (#69).

        Raises:
            ExtensionError: it refused, the connection closed, or no answer came in
                ``quick_seconds``.
        """
        try:
            return await asyncio.wait_for(self.call(command, **params), self.quick_seconds)
        except TimeoutError:
            msg = (
                f"the extension did not answer {command} in {self.quick_seconds:g} s. Press its "
                "reload button in chrome://extensions, then open its popup: it says if it is "
                "connected."
            )
            raise ExtensionError(msg) from None

    async def close(self) -> None:
        """Drop the connection. The extension then detaches from every tab."""
        self._writer.close()
        self._task.cancel()
        with suppress(asyncio.CancelledError, OSError, ValueError):
            await self._task


@dataclass
class _Tab:
    tab_id: int
    session_id: str
    target: dict[str, Any]
    children: set[str] = field(default_factory=set)  # sessions of its frames and workers


class Relay:
    """The DevTools WebSocket Playwright connects to. ``url`` is valid after ``start``."""

    def __init__(self, extension: Extension) -> None:
        self.extension = extension
        self.url = ""
        self._path = f"/cdp/{secrets.token_urlsafe(24)}"
        self._server: asyncio.Server | None = None
        self._client: asyncio.StreamWriter | None = None
        self._tabs: dict[int, _Tab] = {}
        self._attaching: dict[int, asyncio.Task[_Tab]] = {}
        self._auto = False  # Playwright asked for the tabs
        self._sessions = 0
        self._tasks: set[asyncio.Task[Any]] = set()
        self.probe_seconds = _PROBE_SECONDS

    @classmethod
    async def start(
        cls, name: str, directory: Path | None = None, project: str | None = None
    ) -> Relay:
        """Connect to the extension and listen for Playwright.

        Raises:
            ExtensionError: the extension is not reachable.
        """
        relay = cls(await Extension.connect(name, directory, project=project))
        relay._server = await asyncio.start_server(relay._accept, "127.0.0.1", 0)
        port = relay._server.sockets[0].getsockname()[1]
        relay.url = f"ws://127.0.0.1:{port}{relay._path}"
        relay._spawn(relay._events())
        return relay

    async def close(self) -> None:
        """Stop listening and leave the extension."""
        if self._client is not None:
            self._client.close()
        if self._server is not None:
            self._server.close()
        for task in list(self._tasks):
            task.cancel()
        await self.extension.close()

    async def stuck(self) -> Stuck:
        """Which part does not answer now. It takes at most two times ``probe_seconds``.

        The checks, in order: the socket to the host is open; the extension answers ``info``;
        Chrome answers ``Target.getTargetInfo`` for the tab of the oldest DevTools command that
        has no answer. If all pass, that command waits on the page.
        """
        extension = self.extension
        waiting = extension.waiting()
        now = asyncio.get_running_loop().time()
        if extension.closed:
            return Stuck(Part.HOST, waiting, now=now)
        try:
            await asyncio.wait_for(extension.call("info"), self.probe_seconds)
        except TimeoutError:
            return Stuck(Part.EXTENSION, waiting, now=now)
        except ExtensionError:
            return Stuck(Part.HOST, waiting, now=now)
        if waiting is None or waiting.tab_id is None:
            return Stuck(Part.NOTHING, now=now)
        probe = extension.call(
            "cdp.send", tabId=waiting.tab_id, sessionId=None, method=_TAB_PROBE, params={}
        )
        try:
            await asyncio.wait_for(probe, self.probe_seconds)
        except TimeoutError:
            return Stuck(Part.TAB, waiting, now=now)
        except ExtensionError as exc:
            return Stuck(Part.TAB, waiting, str(exc), now)
        return Stuck(Part.RENDERER, waiting, now=now)

    def _spawn(self, work: Coroutine[Any, Any, Any]) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # --- the WebSocket -------------------------------------------------------

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
            headers = {k.lower(): v.strip() for k, _, v in (h.partition(":") for h in head[1:])}
            path = head[0].split(" ")[1] if " " in head[0] else ""
            # A web page can open a WebSocket to localhost; it always sends an Origin.
            if (
                not secrets.compare_digest(path.encode(), self._path.encode())
                or "origin" in headers
                or "sec-websocket-key" not in headers
                or self._client is not None
            ):
                writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                writer.close()
                return
            accept = base64.b64encode(
                hashlib.sha1(headers["sec-websocket-key"].encode() + _GUID).digest()  # noqa: S324 (the RFC says SHA-1)
            )
            writer.write(
                b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n"
            )
            self._client = writer
            await self._messages(reader, writer)
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            writer.close()

    async def _messages(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        parts: list[bytes] = []
        while True:
            opcode, final, data = await read_frame(reader)
            if opcode == _CLOSE:
                return
            if opcode == _PING:
                writer.write(server_frame(_PONG, data))
            elif opcode != _PONG:
                parts.append(data)
                if final:
                    # Tasks start in the order they are made, so commands are forwarded in
                    # order while their replies may come back in any order.
                    self._spawn(self._command(json.loads(b"".join(parts))))
                    parts = []

    def _send(self, message: dict[str, Any]) -> None:
        if self._client is not None and not self._client.is_closing():
            self._client.write(server_frame(_TEXT, json.dumps(message).encode()))

    # --- the browser ---------------------------------------------------------

    async def _command(self, message: dict[str, Any]) -> None:
        reply: dict[str, Any] = {"id": message["id"]}
        session = message.get("sessionId")
        if session:
            reply["sessionId"] = session
        try:
            method, params = message["method"], message.get("params") or {}
            if session:
                reply["result"] = await self._tab_command(session, method, params)
            else:
                reply["result"] = await self._browser_command(method, params)
        except Exception as exc:  # Playwright waits until every command is answered
            reply["error"] = {"code": -32000, "message": str(exc)}
        self._send(reply)

    async def _tab_command(self, session: str, method: str, params: dict[str, Any]) -> Any:
        for tab in self._tabs.values():
            child = session if session in tab.children else None
            if session == tab.session_id or child:
                result = await self.extension.call(
                    "cdp.send", tabId=tab.tab_id, sessionId=child, method=method, params=params
                )
                return result or {}
        raise ExtensionError(f"no tab for the session {session}")

    async def _browser_command(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "Browser.getVersion":
            info = await self.extension.quick("info")
            return {
                "protocolVersion": "1.3",
                "product": f"Chrome/{info['version']}",
                "revision": "",
                "userAgent": info["userAgent"],
                "jsVersion": "",
            }
        if method == "Target.setAutoAttach":
            self._auto = True
            for tab_id in await self.extension.quick("tabs.list"):
                with suppress(ExtensionError):  # a tab Chrome cannot debug, such as chrome://
                    await self._attach(tab_id)
            return {}
        if method == "Target.getTargetInfo":
            return {}
        if method == "Target.createTarget":
            tab_id = await self.extension.quick("tabs.create", url=params.get("url"))
            tab = await self._attach(tab_id)
            return {"targetId": tab.target["targetId"]}
        if method in ("Target.closeTarget", "Target.activateTarget"):
            for tab in self._tabs.values():
                if tab.target["targetId"] == params.get("targetId"):
                    verb = "close" if method == "Target.closeTarget" else "activate"
                    await self.extension.quick(f"tabs.{verb}", tabId=tab.tab_id)
                    return {"success": True}
            return {"success": False}
        if method in _IGNORED:
            return {}
        raise ExtensionError(f"{method} is not available in your Chrome through the extension")

    async def _attach(self, tab_id: int) -> _Tab:
        if tab := self._tabs.get(tab_id):
            return tab
        task = self._attaching.get(tab_id)
        if task is None:
            task = self._attaching[tab_id] = asyncio.create_task(self._attach_new(tab_id))
            task.add_done_callback(lambda _: self._attaching.pop(tab_id, None))
        return await task

    async def _attach_new(self, tab_id: int) -> _Tab:
        target = (await self.extension.quick("cdp.attach", tabId=tab_id))["targetInfo"]
        self._sessions += 1
        tab = self._tabs[tab_id] = _Tab(tab_id, f"cabildo-{self._sessions}", target)
        self._send(
            {
                "method": "Target.attachedToTarget",
                "params": {
                    "sessionId": tab.session_id,
                    "targetInfo": {**target, "attached": True},
                    "waitingForDebugger": False,
                },
            }
        )
        return tab

    async def _attach_quietly(self, tab_id: int) -> None:
        with suppress(ExtensionError):
            await self._attach(tab_id)

    def _detach(self, tab_id: int) -> None:
        if tab := self._tabs.pop(tab_id, None):
            self._send(
                {
                    "method": "Target.detachedFromTarget",
                    "params": {"sessionId": tab.session_id, "targetId": tab.target["targetId"]},
                }
            )

    async def _events(self) -> None:
        while (event := await self.extension.events.get()) is not None:
            method, params = event
            if method == "tab.added" and self._auto:
                self._spawn(self._attach_quietly(params["tabId"]))
            elif method == "tab.removed":
                self._detach(params["tabId"])
            elif method == "cdp.event" and (tab := self._tabs.get(params["tabId"])):
                name, inner = params["method"], params.get("params") or {}
                if name == "Target.attachedToTarget":
                    tab.children.add(inner["sessionId"])
                elif name == "Target.detachedFromTarget":
                    tab.children.discard(inner["sessionId"])
                self._send(
                    {
                        "sessionId": params.get("sessionId") or tab.session_id,
                        "method": name,
                        "params": inner,
                    }
                )
        if self._client is not None:  # the extension or Chrome went away
            self._client.close()
