"""The extension in a real, visible Chromium: ``CABILDO_CHROME_E2E=1``, on a desktop.

Needs the Chromium of ``playwright install chromium``.
"""

from __future__ import annotations

import asyncio
import functools
import http.server
import os
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright
from playwright.sync_api import sync_playwright

from cabildo.browser import blocked, chrome_install, chrome_relay, server
from cabildo.mcp_stdio import ToolError

pytestmark = pytest.mark.skipif(
    os.environ.get("CABILDO_CHROME_E2E") != "1", reason="opens a browser window: set the variable"
)

PAGE = """<title>Shared</title><input aria-label="name">
<button onclick="out.textContent = 'hello ' + document.querySelector('input').value">Go</button>
<p id="out"></p><a href="two.html" target="_blank">open two</a>
<input type="file" id="file" aria-label="upload">"""
COOKIE_COMMANDS = ("Network.getAllCookies", "Network.getCookies", "Page.getCookies")


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass

    def end_headers(self) -> None:
        self.send_header("Set-Cookie", "sid=SECRET-HTTPONLY; HttpOnly")
        super().end_headers()


def no_file_access(profile: Path) -> None:
    """Turn off "Allow access to file URLs" for the extension, as a Web Store install has it.

    An extension loaded from a folder starts with it on. Chrome reloads the extension.
    """
    for _ in range(100):
        if (profile / "DevToolsActivePort").exists():
            break
        time.sleep(0.2)
    port = (profile / "DevToolsActivePort").read_text().split()[0]
    change = """async id => {
        await chrome.developerPrivate.updateProfileConfiguration({inDeveloperMode: true});
        await chrome.developerPrivate.updateExtensionConfiguration(
            {extensionId: id, fileAccess: false});
    }"""
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        page = browser.contexts[0].new_page()
        page.goto("chrome://extensions")
        page.evaluate(change, chrome_install.EXTENSION_ID)
        time.sleep(3)  # the old extension host ends, so ``running_hosts`` sees the new one
        page.close()
        browser.close()


@pytest.fixture
def chrome(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Iterator[str]:
    """A Chromium with the extension and one tab that is not shared; the site's address.

    With the parameter ``no_file_access`` the extension has no access to file URLs.
    """
    limited = getattr(request, "param", None) == "no_file_access"
    debug = getattr(request, "param", None) in ("no_file_access", "debug")
    with tempfile.TemporaryDirectory(prefix="cab", ignore_cleanup_errors=True) as name:
        root = Path(name)
        monkeypatch.setenv("CABILDO_HOME", str(root / "home"))
        (root / "index.html").write_text(PAGE)
        (root / "two.html").write_text("<title>Second</title>")
        (root / "mine.html").write_text("<title>Private</title>")
        handler = functools.partial(Quiet, directory=name)
        site = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=site.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{site.server_address[1]}"
        profile = root / "profile"
        profile.mkdir()
        done = chrome_install.install([profile])
        with sync_playwright() as pw:
            executable = pw.chromium.executable_path
        process = subprocess.Popen(
            [
                executable,
                f"--user-data-dir={profile}",
                f"--load-extension={done.extension}",
                "--no-first-run",
                "--no-default-browser-check",
                "--password-store=basic",
                # Only to reach chrome://extensions, in this temporary profile.
                *(["--remote-debugging-port=0"] if debug else []),
                f"{base}/mine.html",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            if limited:
                no_file_access(profile)
            request.node.profile = profile  # type: ignore[attr-defined]
            yield base
        finally:
            process.terminate()
            process.wait(10)
            site.shutdown()


def test_an_agent_uses_the_shared_tabs_only(chrome: str, tmp_path: Path) -> None:
    async def scenario() -> None:
        for _ in range(60):
            if chrome_install.running_hosts():
                break
            await asyncio.sleep(0.5)
        session = server.Session(own="chrome", output_dir=tmp_path)
        try:
            page = await session.page()
            seen: list[Any] = []

            def keep(found: Any) -> None:
                seen.append(found)

            page.on("request", keep)
            page.on("response", keep)
            await page.goto(f"{chrome}/index.html")
            await page.reload()  # this request sends the cookie
            headers = [await found.all_headers() for found in seen]
            assert headers and "SECRET-HTTPONLY" not in str(headers)
            await page.fill("input", "world")
            await page.click("text=Go")
            assert await page.inner_text("#out") == "hello world"
            async with session._context.expect_page() as opened:  # type: ignore[union-attr]
                await page.click("text=open two")
            await (await opened.value).wait_for_load_state()
            titles = sorted([await p.title() for p in await session.pages()])
            assert titles == ["Second", "Shared"]  # the private tab is not there

            extension = session._relay.extension  # type: ignore[union-attr]
            shared = await extension.call("tabs.list")
            popup = f"chrome-extension://{chrome_install.EXTENSION_ID}/popup.html"
            for url in (popup, " CHROME-EXTENSION" + popup[16:], "file:///etc/hostname",
                        "chrome://version", f"blob:{popup}", f"view-source:{popup}"):  # fmt: skip
                with pytest.raises(chrome_relay.ExtensionError, match="only web pages"):
                    await extension.call("tabs.create", url=url)
                with pytest.raises(chrome_relay.ExtensionError, match="only web pages"):
                    await extension.call(
                        "cdp.send", tabId=shared[0], method="Page.navigate", params={"url": url}
                    )
            with pytest.raises(PlaywrightError):
                await page.goto("http://nothing.invalid/")
            await asyncio.sleep(1)  # Chrome now loads its error page
            assert not page.is_closed()  # a failed load does not unshare the tab
            await page.goto(f"{chrome}/index.html")
            for command in COOKIE_COMMANDS:
                with pytest.raises(chrome_relay.ExtensionError, match="not allowed"):
                    await extension.call("cdp.send", tabId=shared[0], method=command, params={})
            # Chrome numbers tabs in order, so the private tab is just below the first shared one.
            for other in set(range(min(shared) - 6, min(shared))):
                for command in ("cdp.attach", "tabs.close", "tabs.activate"):
                    with pytest.raises(chrome_relay.ExtensionError, match="not in the"):
                        await extension.call(command, tabId=other)
        finally:
            await session.close()

    asyncio.run(asyncio.wait_for(scenario(), 90))


def test_a_page_that_stops_answering_ends_the_call_and_the_next_one_works(
    chrome: str, tmp_path: Path
) -> None:
    """A script that holds the page for 8 s, with a deadline of 3 s (#69)."""
    busy = "() => { const end = Date.now() + 8000; while (Date.now() < end) {} return 1 }"

    async def scenario() -> None:
        for _ in range(60):
            if chrome_install.running_hosts():
                break
            await asyncio.sleep(0.5)
        session = server.Session(own="chrome", output_dir=tmp_path, tool_seconds=3)
        mcp = server.build(session)
        try:
            await mcp.call_tool("browser_navigate", {"url": f"{chrome}/index.html"})
            with pytest.raises(ToolError, match="Stuck: the page in tab") as failed:
                await mcp.call_tool("browser_evaluate", {"function": busy})
            assert "Runtime." in str(failed.value)
            assert session._context is None
            await asyncio.sleep(6)  # the script ends
            assert "Shared" in str(await mcp.call_tool("browser_tabs", {"action": "list"}))
        finally:
            await session.close()

    asyncio.run(asyncio.wait_for(scenario(), 90))


@pytest.mark.parametrize("chrome", ["debug"], indirect=True)
def test_a_screenshot_of_a_minimized_window_says_why_it_got_no_answer(
    chrome: str, tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    """Chrome draws no minimized window, so a screenshot waits. The error then names the window."""
    profile: Path = request.node.profile  # type: ignore[attr-defined]

    async def minimize() -> None:
        port = (profile / "DevToolsActivePort").read_text().split()[0]
        async with async_playwright() as pw:
            person = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            page = next(p for p in person.contexts[0].pages if "index.html" in p.url)
            cdp = await person.contexts[0].new_cdp_session(page)
            found = await cdp.send("Browser.getWindowForTarget")
            await cdp.send(
                "Browser.setWindowBounds",
                {"windowId": found["windowId"], "bounds": {"windowState": "minimized"}},
            )
            await asyncio.sleep(1.5)

    async def scenario() -> None:
        for _ in range(60):
            if chrome_install.running_hosts():
                break
            await asyncio.sleep(0.5)
        session = server.Session(own="chrome", output_dir=tmp_path, tool_seconds=15)
        mcp = server.build(session)
        try:
            await mcp.call_tool("browser_navigate", {"url": f"{chrome}/index.html"})
            shared = [v for v in await session.window_views() if "index.html" in v["url"]]
            assert [v["windowState"] for v in shared] == ["normal"]
            await minimize()
            with pytest.raises(ToolError, match="Chrome window of the tab is minimized"):
                await mcp.call_tool("browser_take_screenshot", {"filename": "hidden.png"})
        finally:
            await session.close()

    asyncio.run(asyncio.wait_for(scenario(), 120))


def test_two_projects_work_at_once_each_in_its_own_window(
    chrome: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BROWSER-8: two projects drive one Chrome, and neither reaches the tabs of the other."""

    async def scenario() -> None:
        for _ in range(60):
            if chrome_install.running_hosts():
                break
            await asyncio.sleep(0.5)
        sessions = []
        try:
            for project in ("crm", "tyko"):
                monkeypatch.setenv("CABILDO_PROJECT", project)
                sessions.append(server.Session(own="chrome", output_dir=tmp_path, wait_seconds=0))
                await (await sessions[-1].page()).goto(f"{chrome}/index.html?{project}")
            crm, tyko = sessions
            for session, name in ((crm, "crm"), (tyko, "tyko")):
                page = await session.page()
                await page.fill("input", name)
                await page.click("text=Go")
                assert await page.inner_text("#out") == f"hello {name}"
                assert await page.screenshot()
                assert [p.url for p in await session.pages()] == [f"{chrome}/index.html?{name}"]
            assert crm._relay and tyko._relay
            theirs = (await crm._relay.extension.call("tabs.list"))[0]
            for command in ("cdp.attach", "tabs.close"):
                with pytest.raises(chrome_relay.ExtensionError, match='"cabildo: tyko"'):
                    await tyko._relay.extension.call(command, tabId=theirs)
            await crm.close()
            assert "?tyko" in (await tyko.page()).url
        finally:
            for session in sessions:
                await session.close()

    asyncio.run(asyncio.wait_for(scenario(), 90))


@pytest.mark.parametrize("chrome", ["debug"], indirect=True)
def test_a_tab_you_share_goes_to_the_project_you_name(
    chrome: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """BROWSER-8: with two projects connected, the popup says which one gets your tab."""
    profile: Path = request.node.profile  # type: ignore[attr-defined]
    share = """async () => {
        const [tab] = await chrome.tabs.query({url: "http://127.0.0.1/*", title: "Private"});
        const state = await chrome.runtime.sendMessage(
            {type: "share", tabId: tab.id, project: "tyko"});
        return state.tabs.filter((t) => t.title === "Private").map((t) => t.project);
    }"""

    async def as_the_person() -> list[str]:
        port = (profile / "DevToolsActivePort").read_text().split()[0]
        async with async_playwright() as pw:
            person = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            popup = await person.contexts[0].new_page()
            await popup.goto(f"chrome-extension://{chrome_install.EXTENSION_ID}/popup.html")
            found = await popup.evaluate(share)
            await popup.close()
            return found

    async def scenario() -> None:
        for _ in range(60):
            if chrome_install.running_hosts():
                break
            await asyncio.sleep(0.5)
        sessions = []
        try:
            for project in ("crm", "tyko"):
                monkeypatch.setenv("CABILDO_PROJECT", project)
                sessions.append(server.Session(own="chrome", output_dir=tmp_path, wait_seconds=0))
                await (await sessions[-1].page()).goto(f"{chrome}/index.html?{project}")
            assert await as_the_person() == ["tyko"]
            await asyncio.sleep(1)  # the new tab of tyko's group attaches
            crm, tyko = sessions
            assert "Private" in [await p.title() for p in await tyko.pages()]
            assert "Private" not in [await p.title() for p in await crm.pages()]
        finally:
            for session in sessions:
                await session.close()

    asyncio.run(asyncio.wait_for(scenario(), 90))


def test_a_refused_page_is_reported_and_the_agent_lets_go(
    chrome: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BROWSER-9: the site answers 403; the agent is told and the tab stays for the person."""
    told: list[str] = []
    monkeypatch.setattr(server.desktop, "notify", lambda _t, body, **_kw: told.append(body))
    # The test site is on this computer, where a 403 is not reported: take that exception away.
    monkeypatch.setattr(blocked, "_LOCAL", frozenset())

    def refuse(self: Quiet) -> None:
        self.send_error(403)

    monkeypatch.setattr(Quiet, "do_POST", refuse, raising=False)

    async def scenario() -> None:
        for _ in range(60):
            if chrome_install.running_hosts():
                break
            await asyncio.sleep(0.5)
        session = server.Session(own="chrome", output_dir=tmp_path)
        mcp = server.build(session)
        try:
            await mcp.call_tool("browser_navigate", {"url": f"{chrome}/index.html"})
            send = "() => { document.body.innerHTML = '<form method=post><button>Pay'; }"
            await mcp.call_tool("browser_evaluate", {"function": send})
            found = str(await mcp.call_tool("browser_click", {"target": "text=Pay"}))
            if "Blocked" not in found:  # the answer can arrive after the click returns
                await asyncio.sleep(1)
                found = str(await mcp.call_tool("browser_console_messages", {}))
            assert "Blocked: 127.0.0.1 refused the page (HTTP 403)" in found
            assert len(told) == 1
            assert session._context is None
        finally:
            await session.close()

    asyncio.run(asyncio.wait_for(scenario(), 60))


def sparse(path: Path, megabytes: int) -> Path:
    """A file of this size that takes no disk space."""
    with path.open("wb") as file:
        file.truncate(megabytes * 2**20)
    return path


async def upload(session: server.Session, mcp: Any, file: Path) -> str:
    """Open the file chooser of the page and answer it with ``file``. The tool's answer."""
    await (await session.page()).click("#file")
    for _ in range(50):
        if session.chooser is not None:
            break
        await asyncio.sleep(0.1)
    return str(await mcp.call_tool("browser_file_upload", {"paths": [str(file)]}))


SIZE = "() => document.querySelector('#file').files[0]?.size ?? -1"


def test_a_file_over_50_mb_is_given_by_its_path(chrome: str, tmp_path: Path) -> None:
    """Playwright refuses to copy more than 50 MB to a browser it takes for remote (#66)."""
    big = sparse(tmp_path / "big.bin", 60)

    async def scenario() -> None:
        for _ in range(60):
            if chrome_install.running_hosts():
                break
            await asyncio.sleep(0.5)
        session = server.Session(own="chrome", output_dir=tmp_path)
        mcp = server.build(session)
        try:
            await mcp.call_tool("browser_navigate", {"url": f"{chrome}/index.html"})
            info = await session._relay.extension.quick("info")  # type: ignore[union-attr]
            assert info["fileAccess"] is True
            assert "refused" not in await upload(session, mcp, big)
            found = await mcp.call_tool("browser_evaluate", {"function": SIZE})
            assert str(big.stat().st_size) in str(found)
        finally:
            await session.close()

    asyncio.run(asyncio.wait_for(scenario(), 90))


@pytest.mark.parametrize("chrome", ["no_file_access"], indirect=True)
def test_without_access_to_file_urls_a_small_file_is_copied_and_a_big_one_is_refused(
    chrome: str, tmp_path: Path
) -> None:
    """Chrome refuses a path from an extension with no access to file URLs (#66)."""
    small = sparse(tmp_path / "small.bin", 2)
    big = sparse(tmp_path / "big.bin", 60)

    async def scenario() -> None:
        for _ in range(60):
            if chrome_install.running_hosts():
                break
            await asyncio.sleep(0.5)
        session = server.Session(own="chrome", output_dir=tmp_path)
        mcp = server.build(session)
        try:
            await mcp.call_tool("browser_navigate", {"url": f"{chrome}/index.html"})
            info = await session._relay.extension.quick("info")  # type: ignore[union-attr]
            assert info["fileAccess"] is False
            assert "refused" not in await upload(session, mcp, small)
            found = await mcp.call_tool("browser_evaluate", {"function": SIZE})
            assert str(small.stat().st_size) in str(found)
            refusal = await upload(session, mcp, big)
            assert "Allow access to file URLs" in refusal
            assert "older than" not in refusal
            found = await mcp.call_tool("browser_evaluate", {"function": SIZE})
            assert str(small.stat().st_size) in str(found)  # the page keeps the first file
        finally:
            await session.close()

    asyncio.run(asyncio.wait_for(scenario(), 120))
