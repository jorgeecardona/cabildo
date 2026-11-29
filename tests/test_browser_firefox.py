"""The Firefox extension's local side: the install, and the pages the browser tools use."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
from typing import Any

import pytest

from cabildo import cli
from cabildo.browser import chrome_host, chrome_relay, firefox_install, firefox_page, server


def test_install_allows_only_this_extension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CABILDO_HOME", str(tmp_path / "bus"))
    (tmp_path / ".mozilla").mkdir()
    monkeypatch.setattr(firefox_install.sys, "platform", "linux")
    assert cli.main(["browser", "extension", "install"]) == 0
    out = capsys.readouterr().out
    assert "browser serve --firefox" in out and "--chrome" not in out
    path = tmp_path / ".mozilla/native-messaging-hosts/dev.cabildo.firefox.json"
    manifest = json.loads(path.read_text())
    assert manifest["allowed_extensions"] == [firefox_install.EXTENSION_ID]
    script = Path(manifest["path"])
    assert os.access(script, os.X_OK)
    assert 'extension host --firefox "$@"' in script.read_text()
    extension = tmp_path / "bus/firefox/extension"
    wanted = json.loads((extension / "manifest.json").read_text())
    assert wanted["browser_specific_settings"]["gecko"]["id"] == firefox_install.EXTENSION_ID
    for name in ("background.js", "page.js", "popup.js", "icons/48.png"):
        assert (extension / name).is_file()
    assert cli.main(["browser", "extension", "status"]) == 0
    assert "Firefox" not in capsys.readouterr().err


def test_the_page_script_is_playwrights_whole_one() -> None:
    script = firefox_install.page_script()
    # What page.js calls. A Playwright that renames one of these breaks the Firefox tools.
    for name in (
        "ariaSnapshot(",
        "parseSelector(",
        "querySelectorAll(",
        "checkElementStates(",
        "expectHitTarget(",
        "selectOptions(",
        "fill(node, value)",
        "focusNode(",
        "retarget(",
        "setInputFiles(",
        "_createAriaRefEngine",
    ):
        assert name in script
    assert script.rstrip().endswith("void 0;")


def test_firefox_is_found_by_its_folder(tmp_path: Path) -> None:
    assert firefox_install.manifest_dir(tmp_path, "linux") is None
    (tmp_path / ".config" / "mozilla").mkdir(parents=True)
    assert firefox_install.manifest_dir(tmp_path, "linux") == (
        tmp_path / ".mozilla" / "native-messaging-hosts"
    )
    assert firefox_install.manifest_dir(tmp_path, "darwin") is None


def test_each_browser_has_its_own_sockets() -> None:
    chrome = chrome_host.socket_dir()
    assert chrome_host.socket_dir(chrome_host.FIREFOX) == chrome.parent / "firefox"


class Extension:
    """In the place of the connection to the extension: one shared tab."""

    def __init__(self) -> None:
        self.events: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.tab = {"id": 7, "url": "https://a.test/", "title": "A"}

    async def call(self, command: str, /, **params: Any) -> Any:
        self.calls.append((command, params))
        if command == "tabs.list":
            return [self.tab]
        if command == "page.run":
            value = {"chooser": True} if params["op"] == "click" else None
            return {"value": value, "tab": self.tab}
        return self.tab

    async def close(self) -> None:
        self.events.put_nowait(None)


def test_events_reach_the_session_and_a_clicked_file_input_takes_files(tmp_path: Path) -> None:
    upload = tmp_path / "note.txt"
    upload.write_text("hi")
    seen: list[Any] = []

    async def scenario() -> None:
        extension = Extension()
        hooks = firefox_page.Hooks(
            console=lambda level, text: seen.append((level, text)),
            request=seen.append,
            chooser=seen.append,
            navigated=lambda: seen.append("navigated"),
        )
        context = firefox_page.FirefoxContext(extension, hooks)  # type: ignore[arg-type]
        await context.refresh()
        page = context.pages[0]
        assert (page.url, await page.title()) == ("https://a.test/", "A")
        await page.locator("aria-ref=e1").click()
        await seen[0].set_files([str(upload)])
        sent = extension.calls[-1][1]["args"]["payloads"][0]
        assert (sent["name"], base64.b64decode(sent["buffer"])) == ("note.txt", b"hi")
        for event in (
            ("console", {"level": "error", "text": "boom"}),
            ("network", {"line": "[GET] https://a.test/ => 200"}),
            ("tab.navigated", {"tabId": 7}),
            ("tab.removed", {"tabId": 7}),
        ):
            extension.events.put_nowait(event)
        await asyncio.sleep(0)
        assert seen[1:] == [("error", "boom"), "[GET] https://a.test/ => 200", "navigated"]
        assert context.pages == []
        await context.close()
        assert not context.is_connected()

    asyncio.run(scenario())


def test_firefox_mode_leaves_the_persons_firefox_alone(tmp_path: Path) -> None:
    mcp = server.build(server.Session(own="firefox", output_dir=tmp_path))

    async def call(name: str, **arguments: Any) -> str:
        return "".join(getattr(b, "text", "") for b in await mcp.call_tool(name, arguments))

    assert mcp.name == "cabildo-firefox"
    assert "your own Firefox" in asyncio.run(call("browser_resize", width=1, height=1))
    assert "nothing to save" in asyncio.run(call("browser_save_logins", domains=["a.test"]))
    assert "close it" in asyncio.run(call("browser_handle_dialog", accept=True))


def test_a_missing_firefox_extension_says_what_to_do(tmp_path: Path) -> None:
    async def scenario() -> None:
        hooks = firefox_page.Hooks(print, print, print, lambda: None)
        await firefox_page.FirefoxContext.connect("x", hooks, tmp_path)

    with pytest.raises(chrome_relay.ExtensionError, match="In Firefox"):
        asyncio.run(scenario())
