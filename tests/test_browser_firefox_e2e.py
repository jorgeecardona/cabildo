"""The extension in a real, visible Firefox: ``CABILDO_FIREFOX_E2E=1``, on a desktop.

Needs a ``firefox`` of version 139 or later. It runs with a temporary home folder and profile, so
it reads and writes nothing of yours. The test loads the extension as a temporary add-on over
WebDriver BiDi; the extension itself does not use it.
"""

from __future__ import annotations

import asyncio
import functools
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from cabildo import onepassword
from cabildo.browser import (
    chrome_host,
    chrome_install,
    chrome_relay,
    credentials,
    firefox_install,
    server,
)
from cabildo.mcp_stdio import McpServer, TextBlock
from cabildo.wsclient import WebSocket

pytestmark = pytest.mark.skipif(
    os.environ.get("CABILDO_FIREFOX_E2E") != "1", reason="opens a browser window: set the variable"
)

PAGE = """<!doctype html><title>Shared</title>
<form id="form"><label>name <input id="name"></label><button>Send</button></form>
<button id="go">Go</button>
<label><input type="checkbox" id="agree"> agree</label>
<select id="pick" aria-label="pick"><option>One</option><option>Two</option></select>
<div id="rich" contenteditable="true" aria-label="rich">old</div>
<input type="file" id="file" aria-label="upload">
<label>user <input id="user"></label><label>pass <input id="pass" type="password"></label>
<p id="out"></p><a href="two.html" target="_blank">open two</a>
<script>
const out = (text) => (document.getElementById("out").textContent = text);
const byId = (id) => document.getElementById(id);
byId("go").onclick = () => { out("hello " + byId("name").value); console.log("clicked", {n: 1}); };
byId("form").onsubmit = (e) => { e.preventDefault(); out("sent " + byId("name").value); };
byId("file").onchange = async (e) => out("file " + (await e.target.files[0].text()));
byId("name").addEventListener("input", (e) => (window.trusted = e.isTrusted));
window.secretOfThePage = 42;
</script>"""
STRICT = """<!doctype html><title>Strict</title><button onclick="1">Strict button</button>"""


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass

    def end_headers(self) -> None:
        self.send_header("Set-Cookie", "sid=SECRET-HTTPONLY; HttpOnly")
        if self.path.startswith("/strict"):
            self.send_header("Content-Security-Policy", "default-src 'self'")
        super().end_headers()


class Bidi:
    """Just enough of WebDriver BiDi to load the extension."""

    def __init__(self, port: int) -> None:
        for _ in range(240):
            try:
                self.socket = WebSocket.connect(f"ws://127.0.0.1:{port}/session", timeout=60)
                break
            except OSError:
                time.sleep(0.5)
        else:
            pytest.fail("Firefox did not open its remote port")
        self.number = 0

    def __call__(self, method: str, **params: Any) -> Any:
        self.number += 1
        self.socket.send(json.dumps({"id": self.number, "method": method, "params": params}))
        while True:
            reply = json.loads(self.socket.recv())
            if reply.get("id") == self.number:
                assert reply.get("type") != "error", reply
                return reply["result"]


@pytest.fixture
def firefox(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A Firefox with the extension and one tab that is not shared; the site's address."""
    binary = shutil.which("firefox")
    if binary is None:
        pytest.skip("no firefox")
    with tempfile.TemporaryDirectory(prefix="cab", ignore_cleanup_errors=True) as name:
        root = Path(name)
        monkeypatch.setenv("CABILDO_HOME", str(root / "cabildo"))
        for page, text in (
            ("index.html", PAGE),
            ("two.html", "<title>Second</title>second"),
            ("mine.html", "<title>Private</title>private"),
            ("strict.html", STRICT),
        ):
            (root / page).write_text(text)
        handler = functools.partial(Quiet, directory=name)
        site = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=site.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{site.server_address[1]}"
        home, profile = root / "home", root / "profile"
        (home / ".mozilla").mkdir(parents=True)
        profile.mkdir()
        manifests = firefox_install.manifest_dir(home)
        assert manifests is not None
        done = firefox_install.install(manifests)
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        env = {**os.environ, "HOME": str(home)}
        env.setdefault("XAUTHORITY", str(Path.home() / ".Xauthority"))
        process = subprocess.Popen(
            [
                binary,
                "--new-instance",
                "-profile",
                str(profile),
                f"--remote-debugging-port={port}",
                f"{base}/mine.html",
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            bidi = Bidi(port)
            bidi("session.new", capabilities={})
            extension = {"type": "path", "path": str(done.extension)}
            bidi("webExtension.install", extensionData=extension)
            yield base
        finally:
            process.terminate()
            process.wait(20)
            site.shutdown()


def ref(snapshot: str, what: str) -> str:
    """The ref of the first element whose snapshot line holds ``what``."""
    found = re.search(rf"{re.escape(what)}[^\n]*?\[ref=(e\d+)\]", snapshot)
    assert found, f"no {what!r} in\n{snapshot}"
    return found[1]


async def tool(mcp: McpServer, name: str, **arguments: Any) -> str:
    blocks = await mcp.call_tool(name, arguments)
    return "\n".join(b.text for b in blocks if isinstance(b, TextBlock))


def test_an_agent_uses_the_shared_tabs_only(firefox: tuple[str, Bidi], tmp_path: Path) -> None:
    async def scenario() -> None:
        for _ in range(120):
            if chrome_install.running_hosts(chrome_host.socket_dir(chrome_host.FIREFOX)):
                break
            await asyncio.sleep(0.5)
        session = server.Session(own="firefox", output_dir=tmp_path)
        # A configured login: discovery from 1Password takes https pages only.
        origin = credentials.Origin("http", "127.0.0.1", int(firefox.rsplit(":", 1)[1]))
        session.logins = {
            "Site": credentials.Credential("Site", origin, "op://v/i/username", "op://v/i/password")
        }
        session.read_secret = lambda ref: onepassword.Secret(
            "hunter2" if ref.endswith("password") else "ada"
        )
        mcp = server.build(session)
        call = functools.partial(tool, mcp)
        try:
            listing = await call("browser_tabs", action="new", url=f"{firefox}/index.html")
            assert "Shared" in listing and "Private" not in listing

            snapshot = await call("browser_snapshot")
            name = ref(snapshot, 'textbox "name"')
            page = await call("browser_type", target=name, text="world")
            assert "world" in page
            assert await call("browser_evaluate", function="() => window.trusted") == "true"
            page = await call("browser_click", target=ref(page, 'button "Go"'))
            assert "hello world" in page
            page = await call("browser_type", target=name, text="again", submit=True)
            assert "sent again" in page
            await call("browser_type", target=name, text=" and again", slowly=True)
            assert "again and again" in await call("browser_snapshot")
            page = await call("browser_type", target="#rich", text="rich text")
            assert "rich text" in page and "old" not in page
            await call(
                "browser_fill_form",
                fields=[
                    {"target": "#agree", "type": "checkbox", "value": "true"},
                    {"target": "#pick", "type": "combobox", "value": "Two"},
                ],
            )
            state = await call(
                "browser_evaluate", function="() => [agree.checked, pick.value, secretOfThePage]"
            )
            assert json.loads(state) == [True, "Two", 42]
            assert await call("browser_evaluate", function="e => e.id", target="#go") == '"go"'
            await call("browser_hover", target="#go")
            await call("browser_press_key", key="Tab")
            await call("browser_wait_for", text="sent again", text_gone="no such text")

            upload = tmp_path / "upload.txt"
            upload.write_text("from this computer")
            await call("browser_click", target="#file")
            await call("browser_file_upload", paths=[str(upload)])
            await call("browser_wait_for", text="file from this computer")

            filled = await call(
                "browser_login",
                site="Site",
                username_target="#user",
                password_target="#pass",  # noqa: S106
            )
            assert filled.startswith("filled Site") and "hunter2" not in filled
            assert "refused" in await call("browser_evaluate", function="() => 1")

            assert "[GET]" in await call("browser_network_requests")
            assert "SECRET-HTTPONLY" not in await call("browser_network_requests", static=True)
            assert 'clicked {"n":1}' in await call("browser_console_messages")
            for options in ({}, {"full_page": True}, {"target": "#go"}, {"type": "jpeg"}):
                file = f"shot{len(options)}{'-'.join(options)}.png"
                assert "saved" in await call("browser_take_screenshot", filename=file, **options)
                assert (tmp_path / file).stat().st_size > 500

            await call("browser_navigate", url=f"{firefox}/index.html")
            page = await call("browser_click", target="text=open two")
            await asyncio.sleep(2)
            listing = await call("browser_tabs", action="list")
            assert "Second" in listing and "Private" not in listing

            await call("browser_navigate", url=f"{firefox}/strict.html")
            assert "Strict button" in await call("browser_snapshot")
            with pytest.raises(Exception, match="Content Security Policy"):
                await call("browser_evaluate", function="() => 1")
            page = await call("browser_navigate_back")
            assert "Title: Shared" in page

            context = session._firefox
            assert context is not None
            extension = context.extension
            shared = [t["id"] for t in await extension.call("tabs.list")]
            for url in ("file:///etc/hostname", "about:config", "data:text/html,x"):
                with pytest.raises(chrome_relay.ExtensionError, match="only web pages"):
                    await extension.call("tabs.create", url=url)
                with pytest.raises(chrome_relay.ExtensionError, match="only web pages"):
                    await extension.call("tab.navigate", tabId=shared[0], url=url)
            # Firefox numbers tabs in order, so the private tab has a smaller number.
            for other in set(range(1, min(shared))):
                for command in ("tabs.close", "tabs.activate", "page.screenshot"):
                    with pytest.raises(chrome_relay.ExtensionError, match="not in the"):
                        await extension.call(command, tabId=other, format="png")

            await asyncio.sleep(45)  # Firefox suspends an idle background script after 30 s
            listing = await call("browser_tabs", action="list")
            found = re.search(r"- (\d+):[^\n]*\[Shared\]", listing)
            assert found, listing
            after = await call("browser_tabs", action="close", index=int(found[1]))
            assert "Shared" not in after and "Second" in after
        finally:
            await session.close()

    asyncio.run(asyncio.wait_for(scenario(), 240))
