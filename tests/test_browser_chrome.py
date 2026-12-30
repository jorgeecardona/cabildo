"""The Chrome extension's local side: messages, the host, the relay, the install."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from cabildo import cli
from cabildo.browser import chrome_host, chrome_install, chrome_relay, server
from cabildo.mcp_stdio import ToolError
from cabildo.wsclient import WebSocket, WebSocketError


@pytest.fixture
def short_dir() -> Iterator[Path]:
    """A folder with a short path: a Unix socket path has about 100 characters."""
    with tempfile.TemporaryDirectory(prefix="cab") as name:
        yield Path(name)


def decode(frames: bytes) -> list[dict[str, Any]]:
    return list(chrome_host.read_native(io.BytesIO(frames)))


def test_a_message_to_chrome_round_trips() -> None:
    message = {"type": "call", "id": 1, "method": "info"}
    assert decode(b"".join(chrome_host.native_frames(message))) == [message]


def test_a_large_message_to_chrome_is_sent_in_parts_under_1_mb() -> None:
    message = {"type": "call", "id": 1, "params": 'é"\\' * 700_000}
    frames = list(chrome_host.native_frames(message))
    assert len(frames) > 1
    assert all(len(f) < 1_000_000 for f in frames)
    parts = decode(b"".join(frames))
    assert [p["index"] for p in parts] == list(range(parts[0]["count"]))
    assert json.loads("".join(p["data"] for p in parts)) == message


class Browser:
    """A host with a thread in the place of the extension: it answers the host's calls."""

    def __init__(self, directory: Path) -> None:
        to_host, self.write = os.pipe()
        self.read, from_host = os.pipe()
        self.stdin = os.fdopen(to_host, "rb")
        self.stdout = os.fdopen(from_host, "wb")
        self.extension_in = os.fdopen(self.read, "rb")
        self.extension_out = os.fdopen(self.write, "wb")
        self.calls: list[dict[str, Any]] = []
        self.clients: list[str | None] = []
        self.messages: list[dict[str, Any]] = []  # about clients, as the extension got them
        self.silent: set[str] = set()  # commands and DevTools methods that get no answer
        self.host = chrome_host.Host(self.stdout)
        self.path = directory / "host-1.sock"
        self.server = chrome_host.listen(self.path)
        for work in (self._accept, self._extension, self._from_chrome):
            threading.Thread(target=work, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self.host.serve_client, args=(conn,), daemon=True).start()

    def _from_chrome(self) -> None:
        for message in chrome_host.read_native(self.stdin):
            self.host.from_chrome(message)

    def send(self, message: dict[str, Any]) -> None:
        for frame in chrome_host.native_frames(message):
            self.extension_out.write(frame)
        self.extension_out.flush()

    def _extension(self) -> None:
        for message in chrome_host.read_native(self.extension_in):
            if message["type"] == "client":
                self.messages.append(message)
                self.clients.append(message["name"])
                continue
            self.calls.append(message)
            method, params = message["method"], message["params"]
            if {method, params.get("method")} & self.silent:
                continue
            if method == "cdp.send" and params["method"] == "Network.getAllCookies":
                self.send({"type": "error", "id": message["id"], "error": "not allowed"})
                continue
            results: dict[str, Any] = {
                "info": {"version": "150.0", "userAgent": "UA"},
                "tabs.list": [7],
                "cdp.attach": {"targetInfo": {"targetId": "T7", "type": "page"}},
                "cdp.send": {"did": params.get("method")},
            }
            self.send({"type": "result", "id": message["id"], "result": results.get(method)})

    def close(self) -> None:
        self.server.close()
        self.extension_out.close()


@pytest.fixture
def browser(short_dir: Path) -> Iterator[Browser]:
    found = Browser(short_dir)
    yield found
    found.close()


def test_the_socket_opens_for_its_user_only(browser: Browser) -> None:
    assert browser.path.stat().st_mode & 0o777 == 0o600
    assert browser.path.parent.stat().st_mode & 0o777 == 0o700


def test_one_browser_server_at_a_time(browser: Browser) -> None:
    async def reported(count: int) -> None:
        """Wait until the thread in the place of the extension heard of ``count`` changes."""
        for _ in range(1000):
            if len(browser.clients) >= count:
                return
            await asyncio.sleep(0.01)

    async def scenario() -> None:
        first = await chrome_relay.Extension.connect("first", browser.path.parent)
        with pytest.raises(chrome_relay.ExtensionError, match="in use by first"):
            await chrome_relay.Extension.connect("second", browser.path.parent)
        await first.close()
        await reported(2)
        second = await chrome_relay.Extension.connect("second", browser.path.parent)
        await reported(3)
        await second.close()

    asyncio.run(scenario())
    assert browser.clients[:3] == ["first", None, "second"]


async def until(done: Callable[[], object]) -> None:
    """Wait for a thread of the host or of the extension's stand-in."""
    for _ in range(1000):
        if done():
            return
        await asyncio.sleep(0.01)


async def several(browser: Browser) -> None:
    """Say what an extension that keeps a tab group for each project says."""
    browser.send({"type": "hello", "several": True})
    await until(lambda: browser.host._several)


def test_two_projects_use_chrome_at_once(browser: Browser) -> None:
    """BROWSER-8: each project has its own server connected, and gets its own answers."""

    async def scenario() -> None:
        await several(browser)
        directory = browser.path.parent
        crm = await chrome_relay.Extension.connect("crm (process 1)", directory, project="crm")
        tyko = await chrome_relay.Extension.connect("tyko (process 2)", directory, project="tyko")
        assert (await crm.quick("tabs.list"), await tyko.quick("tabs.list")) == ([7], [7])
        assert [c["client"] for c in browser.calls] == [1, 2]
        await crm.close()
        await until(lambda: len(browser.clients) >= 3)
        assert await tyko.quick("tabs.list") == [7]
        await tyko.close()

    asyncio.run(scenario())
    assert [(m["id"], m.get("project")) for m in browser.messages[:3]] == [
        (1, "crm"),
        (2, "tyko"),
        (1, None),
    ]


def test_two_agents_of_one_project_take_turns(browser: Browser) -> None:
    async def scenario() -> None:
        await several(browser)
        directory = browser.path.parent
        first = await chrome_relay.Extension.connect("crm (process 1)", directory, project="crm")
        with pytest.raises(chrome_relay.ExtensionError, match=r"in use by crm \(process 1\)"):
            await chrome_relay.Extension.connect("crm (process 2)", directory, project="crm")
        # A server of an older cabildo sends its name only: the folder is its project.
        with pytest.raises(chrome_relay.ExtensionError, match="in use by"):
            await chrome_relay.Extension.connect("crm (process 3)", directory)
        await first.close()

    asyncio.run(scenario())


def test_an_event_reaches_the_project_it_is_for(browser: Browser) -> None:
    async def scenario() -> None:
        await several(browser)
        directory = browser.path.parent
        crm = await chrome_relay.Extension.connect("crm", directory, project="crm")
        tyko = await chrome_relay.Extension.connect("tyko", directory, project="tyko")
        for client, tab in ((2, 8), (1, 7)):
            browser.send(
                {"type": "event", "client": client, "method": "tab.added",
                 "params": {"tabId": tab}}
            )  # fmt: skip
        assert await asyncio.wait_for(crm.events.get(), 5) == ("tab.added", {"tabId": 7})
        assert await asyncio.wait_for(tyko.events.get(), 5) == ("tab.added", {"tabId": 8})
        assert crm.events.empty() and tyko.events.empty()
        await crm.close()
        await tyko.close()

    asyncio.run(scenario())


def test_no_host_says_what_to_do(short_dir: Path) -> None:
    stale = short_dir / "host-2.sock"
    chrome_host.listen(stale).close()
    with pytest.raises(chrome_relay.ExtensionError, match="extension install"):
        asyncio.run(chrome_relay.Extension.connect("x", short_dir))
    assert not stale.exists()


def test_two_connected_chromes_are_refused(short_dir: Path) -> None:
    both = [chrome_host.listen(short_dir / f"host-{n}.sock") for n in (1, 2)]
    with pytest.raises(chrome_relay.ExtensionError, match="2 Chromes"):
        asyncio.run(chrome_relay.Extension.connect("x", short_dir))
    for found in both:
        found.close()


def ask(ws: WebSocket, id_: int, method: str, **more: Any) -> list[dict[str, Any]]:
    """Send a command; the messages up to and including its reply."""
    ws.send(json.dumps({"id": id_, "method": method, **more}))
    got = []
    while not got or got[-1].get("id") != id_:
        got.append(json.loads(ws.recv()))
    return got


def test_the_relay_answers_playwright(browser: Browser) -> None:
    def talk(url: str) -> None:
        ws = WebSocket.connect(url)
        assert ask(ws, 1, "Browser.getVersion")[-1]["result"]["product"] == "Chrome/150.0"
        event, reply = ask(ws, 2, "Target.setAutoAttach", params={})
        assert event["method"] == "Target.attachedToTarget" and reply["result"] == {}
        session = event["params"]["sessionId"]
        sent = ask(ws, 3, "Page.enable", sessionId=session)[-1]
        assert sent == {"id": 3, "sessionId": session, "result": {"did": "Page.enable"}}
        refused = ask(ws, 4, "Network.getAllCookies", sessionId=session)[-1]
        assert refused["error"]["message"] == "not allowed"
        assert "error" in ask(ws, 5, "Storage.getCookies")[-1]
        browser.send(
            {"type": "event", "method": "cdp.event",
             "params": {"tabId": 7, "method": "Page.loadEventFired", "params": {}}}
        )  # fmt: skip
        assert json.loads(ws.recv())["sessionId"] == session
        browser.send({"type": "event", "method": "tab.removed", "params": {"tabId": 7}})
        assert json.loads(ws.recv())["method"] == "Target.detachedFromTarget"
        ws.close()

    async def scenario() -> None:
        relay = await chrome_relay.Relay.start("t", browser.path.parent)
        try:
            await asyncio.to_thread(talk, relay.url)
        finally:
            await relay.close()

    asyncio.run(scenario())


def test_the_relay_refuses_web_pages_and_guesses(browser: Browser) -> None:
    def talk(url: str) -> None:
        with pytest.raises(WebSocketError, match="403"):
            WebSocket.connect(url, headers={"Origin": "https://evil.test"})
        with pytest.raises(WebSocketError, match="403"):
            WebSocket.connect(url.rsplit("/", 1)[0] + "/guess")

    async def scenario() -> None:
        relay = await chrome_relay.Relay.start("t", browser.path.parent)
        try:
            await asyncio.to_thread(talk, relay.url)
        finally:
            await relay.close()

    asyncio.run(scenario())


def test_the_extension_id_is_the_one_of_its_key() -> None:
    manifest = json.loads((chrome_install.SOURCE / "manifest.json").read_text())
    digest = hashlib.sha256(base64.b64decode(manifest["key"])).hexdigest()[:32]
    assert "".join(chr(ord("a") + int(c, 16)) for c in digest) == chrome_install.EXTENSION_ID


def test_profile_dirs_are_the_ones_that_exist(tmp_path: Path) -> None:
    (tmp_path / ".config" / "google-chrome-unstable").mkdir(parents=True)
    mac = tmp_path / "Library" / "Application Support" / "Google" / "Chrome"
    mac.mkdir(parents=True)
    assert chrome_install.profile_dirs(tmp_path, "linux") == (
        tmp_path / ".config" / "google-chrome-unstable",
    )
    assert chrome_install.profile_dirs(tmp_path, "darwin") == (mac,)


def test_install_allows_only_this_extension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CABILDO_HOME", str(tmp_path / "bus"))
    (tmp_path / ".config" / "chromium").mkdir(parents=True)
    monkeypatch.setattr(chrome_install.sys, "platform", "linux")
    assert cli.main(["browser", "extension", "install"]) == 0
    out = capsys.readouterr().out
    path = tmp_path / ".config/chromium/NativeMessagingHosts/dev.cabildo.chrome.json"
    manifest = json.loads(path.read_text())
    assert manifest["allowed_origins"] == [f"chrome-extension://{chrome_install.EXTENSION_ID}/"]
    script = Path(manifest["path"])
    assert os.access(script, os.X_OK)
    assert str(tmp_path / "bus") in script.read_text()
    assert (tmp_path / "bus/chrome/extension/background.js").is_file()
    assert "browser serve --chrome" in out
    assert cli.main(["browser", "extension", "status"]) == 0
    assert "not connected" in capsys.readouterr().out


def test_a_running_host_is_counted(short_dir: Path) -> None:
    live = chrome_host.listen(short_dir / "host-1.sock")
    chrome_host.listen(short_dir / "host-2.sock").close()
    assert chrome_install.running_hosts(short_dir) == 1
    live.close()


def test_chrome_mode_leaves_the_persons_chrome_alone(tmp_path: Path) -> None:
    session = server.Session(own="chrome", output_dir=tmp_path)
    mcp = server.build(session)

    async def call(name: str, **arguments: Any) -> str:
        return str(await mcp.call_tool(name, arguments))

    assert "keeps its size" in asyncio.run(call("browser_resize", width=1, height=1))
    assert "nothing to save" in asyncio.run(call("browser_save_logins", domains=["a.test"]))


def test_the_host_ends_when_chrome_closes_it(
    short_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CABILDO_HOME", str(short_dir))
    assert chrome_host.run(io.BytesIO(), io.BytesIO()) == 0
    assert not list((short_dir / "chrome").glob("*.sock"))


class RelayedPage:
    """In the place of Playwright's page: its title is one DevTools command through the relay."""

    url = "https://stuck.test/"

    def __init__(self, ws: WebSocket, session_id: str) -> None:
        self.ws = ws
        self.session_id = session_id

    async def title(self) -> str:
        reply = await asyncio.to_thread(
            ask, self.ws, 9, "Runtime.evaluate", sessionId=self.session_id, params={}
        )
        return str(reply[-1].get("result") or reply[-1]["error"])


@dataclass
class RelayedSession(server.Session):
    """A session on the real relay and host. A WebSocket stands in for Playwright."""

    directory: Path | None = None
    connects: int = 0

    async def _connect_chrome(self) -> Any:
        self.connects += 1
        self._relay = await chrome_relay.Relay.start("t", self.directory)
        self._relay.probe_seconds = 0.3
        ws = await asyncio.to_thread(WebSocket.connect, self._relay.url)
        ws.settimeout(None)
        event = (await asyncio.to_thread(ask, ws, 1, "Target.setAutoAttach", params={}))[0]
        page = RelayedPage(ws, event["params"]["sessionId"])

        class Context:
            pages = [page]  # noqa: RUF012

        return Context()


@pytest.mark.parametrize(
    ("silent", "stuck"),
    [
        ({"Runtime.evaluate"}, "Stuck: the page in tab 7"),
        ({"Runtime.evaluate", "Target.getTargetInfo"}, "Stuck: Chrome's debugger for tab 7"),
        ({"Runtime.evaluate", "info"}, "Stuck: the extension"),
    ],
)
def test_a_tool_call_ends_with_what_is_stuck_and_the_next_call_reconnects(
    browser: Browser, tmp_path: Path, silent: set[str], stuck: str
) -> None:
    """A tab or extension that stops answering no longer holds a tool call for hours (#69)."""
    session = RelayedSession(own="chrome", output_dir=tmp_path, directory=browser.path.parent)
    session.tool_seconds = 0.5
    mcp = server.build(session)

    async def tabs() -> str:
        return str(await asyncio.wait_for(mcp.call_tool("browser_tabs", {"action": "list"}), 10))

    async def scenario() -> None:
        try:
            assert "did" in await tabs()
            browser.silent |= silent
            started = time.monotonic()
            with pytest.raises(ToolError, match=r"browser_tabs got no answer in 0\.5 s") as failed:
                await tabs()
            assert time.monotonic() - started < 3
            assert stuck in str(failed.value)
            assert "Runtime.evaluate" in str(failed.value)
            assert "next call connects again" in str(failed.value)
            browser.silent.clear()
            for _ in range(500):  # the host hears that the server left
                if browser.clients[-1] is None:
                    break
                await asyncio.sleep(0.01)
            assert "did" in await tabs()
            assert session.connects == 2
        finally:
            if session._relay is not None:
                await session._relay.close()  # ends the thread that waits for a reply

    asyncio.run(scenario())


def test_a_closed_host_is_named(browser: Browser) -> None:
    async def scenario() -> chrome_relay.Stuck:
        relay = await chrome_relay.Relay.start("t", browser.path.parent)
        await relay.extension.close()
        try:
            return await relay.stuck()
        finally:
            await relay.close()

    found = asyncio.run(scenario())
    assert found.part is chrome_relay.Part.HOST
    assert "open the extension's popup" in found.message()


def test_a_command_of_the_extension_itself_has_a_limit(browser: Browser) -> None:
    browser.silent.add("info")

    async def scenario() -> None:
        relay = await chrome_relay.Relay.start("t", browser.path.parent)
        relay.extension.quick_seconds = 0.2
        try:
            with pytest.raises(chrome_relay.ExtensionError, match=r"did not answer info in 0\.2 s"):
                await relay._browser_command("Browser.getVersion", {})
        finally:
            await relay.close()

    asyncio.run(scenario())


def test_a_step_with_its_own_limit_adds_it_to_the_deadline(
    browser: Browser, tmp_path: Path
) -> None:
    """``browser_wait_for`` with a time longer than the deadline is not cut (#69)."""
    session = RelayedSession(own="chrome", output_dir=tmp_path, directory=browser.path.parent)
    session.tool_seconds = 0.5

    async def scenario() -> str:
        try:
            page = (await session.pages())[0]
            page.aria_snapshot = lambda **_kw: asyncio.sleep(0, "- snapshot")  # type: ignore[attr-defined]
            page.frames = []  # type: ignore[attr-defined]
            mcp = server.build(session)
            return str(await mcp.call_tool("browser_wait_for", {"time": 1.0}))
        finally:
            await session.close()

    assert "- snapshot" in asyncio.run(scenario())
