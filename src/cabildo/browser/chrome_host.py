"""The program Chrome or Firefox starts for the cabildo extension (``browser extension host``).

It passes messages between the extension and the browser servers: one server for each project
at a time, several projects at once. An extension that does not say it can do that (Firefox, and
Chrome's before 0.0.5) gets one server at a time.

- to Chrome over stdin and stdout, in Chrome's native messaging format (a 4-byte length, then
  JSON);
- to the browser server over a Unix socket that only this user can open, one JSON object per
  line. The socket is ``<cabildo home>/chrome/host-<pid>.sock``.

It opens no network port. It ends when the browser closes its stdin. Firefox has the same
messaging format; its sockets are in ``<cabildo home>/firefox``.
"""

from __future__ import annotations

import json
import os
import socket
import struct
import sys
import threading
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from cabildo import store
from cabildo.browser import log

# Chrome refuses a message from a native host over 1 MB. A larger one is sent in parts of this
# many characters: even when every character needs a 6-byte escape, a part stays under 1 MB.
_PART_CHARS = 150_000
_LIMIT_BYTES = 900_000

Message = dict[str, Any]
IN_USE = "the browser is in use by"  # what a second client is told; the server waits on it


@dataclass(frozen=True)
class Flavor:
    """What differs between the browsers the extension runs in."""

    folder: str  # under the cabildo home: the extension's files, host script and sockets
    host_name: str  # of the native messaging manifest; background.js connects to it
    plural: str  # as in "connected in 2 Chromes"


CHROME = Flavor("chrome", "dev.cabildo.chrome", "Chromes")
FIREFOX = Flavor("firefox", "dev.cabildo.firefox", "Firefoxes")


def socket_dir(flavor: Flavor = CHROME) -> Path:
    """Where the sockets of the running hosts of one browser are."""
    return store.home() / flavor.folder


def read_native(stream: BinaryIO) -> Iterator[Message]:
    """The messages Chrome writes to ``stream``, until it closes it."""
    while len(head := stream.read(4)) == 4:
        (length,) = struct.unpack("=I", head)
        body = stream.read(length)
        if len(body) < length:
            return
        yield json.loads(body)


def native_frames(message: Message) -> Iterator[bytes]:
    """``message`` as the frames to write to Chrome: one, or its parts when it is too large."""
    text = json.dumps(message)
    bodies = [text.encode()]
    if len(bodies[0]) > _LIMIT_BYTES:
        parts = [text[i : i + _PART_CHARS] for i in range(0, len(text), _PART_CHARS)]
        bodies = [
            json.dumps({"type": "part", "index": i, "count": len(parts), "data": part}).encode()
            for i, part in enumerate(parts)
        ]
    for body in bodies:
        yield struct.pack("=I", len(body)) + body


@dataclass
class _Client:
    conn: socket.socket
    name: str
    project: str  # its agents share one tab group, so one server of a project at a time


class Host:
    """Messages between the browser and the connected browser servers."""

    def __init__(self, to_chrome: BinaryIO) -> None:
        self._out = to_chrome
        self._lock = threading.Lock()  # guards the fields below and both writers
        self._clients: dict[int, _Client] = {}
        self._calls: dict[int, tuple[int, int]] = {}  # our call id -> client, its call id
        self._next = 0
        self._next_client = 0
        self._several = False  # the extension keeps the tabs of each project apart

    def _to_chrome(self, message: Message) -> None:
        for frame in native_frames(message):
            self._out.write(frame)
        self._out.flush()

    def _to_client(self, client_id: int | None, message: Message) -> None:
        # An extension for one server names none.
        if client_id is None:
            client_id = next(iter(self._clients), None)
        client = self._clients.get(client_id) if client_id is not None else None
        if client is not None:
            with suppress(OSError):
                client.conn.sendall(json.dumps(message).encode() + b"\n")

    def from_chrome(self, message: Message) -> None:
        """Pass a result or an event to its server. A result of one that left is dropped."""
        with self._lock:
            if message.get("type") == "hello":
                self._several = bool(message.get("several"))
            elif message.get("type") == "event":
                self._to_client(message.get("client"), message)
            elif message.get("type") in ("result", "error"):
                theirs = self._calls.pop(message.get("id", -1), None)
                if theirs is not None:
                    self._to_client(theirs[0], {**message, "id": theirs[1]})

    def _holder(self, project: str) -> _Client | None:
        """The connected server that keeps a new one of ``project`` out, if any."""
        held = [c for c in self._clients.values() if not self._several or c.project == project]
        return held[0] if held else None

    def serve_client(self, conn: socket.socket) -> None:
        """Serve one connection until it closes. It is refused while its project has one."""
        with conn, conn.makefile("rb") as lines:
            try:
                hello = json.loads(lines.readline() or b"null")
                name = str(hello["name"])
                # A server of an older cabildo sends its name only: "<folder> (process N)".
                project = str(hello.get("project") or name.split(" (process ", maxsplit=1)[0])
            except (ValueError, KeyError, TypeError, AttributeError, OSError):
                return
            slot = _Slot(self, _Client(conn, name, project))
            if not slot.step("connect"):
                with self._lock:
                    holder = self._holder(project)
                reason = f"{IN_USE} {holder.name if holder else 'another server'}"
                log.record("refused", client=name, holder=holder.name if holder else "")
                with suppress(OSError):
                    refusal = {"type": "refused", "reason": reason}
                    conn.sendall(json.dumps(refusal).encode() + b"\n")
                return
            client_id = slot.client_id
            try:
                for line in lines:
                    call = json.loads(line)
                    with self._lock:
                        self._next += 1
                        self._calls[self._next] = (client_id, call["id"])
                        self._to_chrome(
                            {**call, "type": "call", "id": self._next, "client": client_id}
                        )
            except (ValueError, KeyError, TypeError, OSError):
                pass
            finally:
                log.record("client_left", client=name)
                slot.step("leave")


class _Slot:
    """The ``musil.machine.Store`` of one server's place in ``Host``."""

    def __init__(self, host: Host, client: _Client) -> None:
        self.host = host
        self.client = client
        self.client_id = 0  # set when it connects

    def load(self) -> str:
        from .slot_model import FREE, HELD

        if self.client_id:  # connected: its own place
            return HELD if self.client_id in self.host._clients else FREE
        return HELD if self.host._holder(self.client.project) is not None else FREE

    def compare_and_set(self, expected: str, new: str) -> bool:
        from .slot_model import HELD

        host = self.host
        with host._lock:
            if self.load() != expected:
                return False
            if new == HELD:
                host._next_client += 1
                self.client_id = host._next_client
                host._clients[self.client_id] = self.client
                log.record("client_connected", client=self.client.name)
                host._to_client(self.client_id, {"type": "welcome"})
                host._to_chrome(
                    {
                        "type": "client",
                        "id": self.client_id,
                        "name": self.client.name,
                        "project": self.client.project,
                    }
                )
            else:
                del host._clients[self.client_id]
                host._calls = {k: v for k, v in host._calls.items() if v[0] != self.client_id}
                with suppress(OSError):
                    host._to_chrome({"type": "client", "id": self.client_id, "name": None})
        return True

    def step(self, action: str) -> bool:
        """Run one action of ``slot_model.MODEL``; False when the state does not allow it."""
        from musil.machine import Conflict, Machine, Refused  # here: REL-13

        from .slot_model import MODEL

        machine = Machine(MODEL, self)
        while True:
            try:
                machine.apply(action)
            except Conflict:
                continue
            except Refused:
                return False
            return True


def listen(path: Path) -> socket.socket:
    """A Unix socket at ``path`` that only this user can open."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    path.unlink(missing_ok=True)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    path.chmod(0o600)
    server.listen()
    return server


def run(
    stdin: BinaryIO | None = None, stdout: BinaryIO | None = None, flavor: Flavor = CHROME
) -> int:
    """Serve the browser on ``stdin`` and ``stdout`` until it closes them."""
    source: BinaryIO = sys.stdin.buffer if stdin is None else stdin
    sink: BinaryIO = sys.stdout.buffer if stdout is None else stdout
    host = Host(sink)
    path = socket_dir(flavor) / f"host-{os.getpid()}.sock"
    server = listen(path)

    def accept() -> None:
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            threading.Thread(target=host.serve_client, args=(conn,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    try:
        for message in read_native(source):
            host.from_chrome(message)
    finally:
        server.close()
        path.unlink(missing_ok=True)
    return 0
