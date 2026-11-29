"""Firefox, through the cabildo extension, for the browser tools of ``server``.

Playwright cannot drive the person's Firefox: that needs Firefox's DevTools protocol, which no
extension can reach. These classes have the part of Playwright's ``BrowserContext``, ``Page`` and
``Locator`` that the tools use, and each call is a command of the extension
(``firefox/background.js``), which limits it to the tabs of the ``cabildo`` tab group.
"""

from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cabildo.browser import chrome_host, chrome_relay

NOT_CONNECTED = (
    "the cabildo extension is not connected. In Firefox, open the extension's popup: it says "
    "why. To install it, run `cabildo browser extension install`."
)
_WAIT_MS = 30_000
_POLL_SECONDS = 0.25


@dataclass(frozen=True)
class Hooks:
    """What the browser server records of the shared tabs."""

    console: Callable[[str, str], None]  # level, text
    request: Callable[[str], None]  # "[GET] url => 200"
    chooser: Callable[[FirefoxFileChooser], None]
    navigated: Callable[[], None]  # a shared tab left its document


@dataclass(frozen=True)
class TabInfo:
    """A shared tab as the extension reports it."""

    tab_id: int
    url: str
    title: str

    @classmethod
    def of(cls, told: dict[str, Any]) -> TabInfo:
        return cls(told["id"], told.get("url", ""), told.get("title", ""))


class FirefoxContext:
    """The tabs of the ``cabildo`` tab group."""

    def __init__(self, extension: chrome_relay.Extension, hooks: Hooks) -> None:
        self.extension = extension
        self.hooks = hooks
        self._pages: dict[int, FirefoxPage] = {}
        self._gone = False
        self._events = asyncio.create_task(self._read_events())

    @classmethod
    async def connect(
        cls, name: str, hooks: Hooks, directory: Path | None = None
    ) -> FirefoxContext:
        """Connect to the extension.

        Raises:
            ExtensionError: it is not connected, in use, or connected in several Firefoxes.
        """
        extension = await chrome_relay.Extension.connect(
            name, directory, chrome_host.FIREFOX, NOT_CONNECTED
        )
        context = cls(extension, hooks)
        try:
            await context.refresh()
        except BaseException:
            await context.close()
            raise
        return context

    @property
    def pages(self) -> list[FirefoxPage]:
        return list(self._pages.values())

    def is_connected(self) -> bool:
        return not self._gone

    def keep(self, told: dict[str, Any]) -> FirefoxPage:
        """The page of a tab the extension told about, with what it says of it now."""
        info = TabInfo.of(told)
        page = self._pages.get(info.tab_id)
        if page is None:
            page = self._pages[info.tab_id] = FirefoxPage(self, info)
        page.info = info
        return page

    async def refresh(self) -> None:
        """Take what the extension says now of every shared tab."""
        for told in await self.extension.call("tabs.list"):
            self.keep(told)

    def forget(self, tab_id: int) -> None:
        self._pages.pop(tab_id, None)

    async def _read_events(self) -> None:
        while (found := await self.extension.events.get()) is not None:
            method, params = found
            if method in ("tab.added", "tab.updated"):
                self.keep(params["tab"])
            elif method == "tab.removed":
                self.forget(params["tabId"])
            elif method == "tab.navigated":
                self.hooks.navigated()
            elif method == "console":
                self.hooks.console(params["level"], params["text"])
            elif method == "network":
                self.hooks.request(params["line"])
        self._gone = True

    async def new_page(self) -> FirefoxPage:
        return self.keep(await self.extension.call("tabs.create"))

    async def close(self) -> None:
        """Disconnect. Firefox and its tabs stay."""
        self._gone = True
        self._events.cancel()
        await self.extension.close()


class FirefoxPage:
    """One shared tab."""

    def __init__(self, context: FirefoxContext, info: TabInfo) -> None:
        self.context = context
        self.info = info
        self.keyboard = _Keyboard(self)
        self.frames: list[Any] = []  # only the top frame is reached

    @property
    def url(self) -> str:
        return self.info.url

    async def call(self, command: str, /, **params: Any) -> Any:
        """The result of one extension command on this tab."""
        return await self.context.extension.call(command, tabId=self.info.tab_id, **params)

    async def run(self, op: str, **args: Any) -> Any:
        """The result of one operation of ``page.js`` on this tab."""
        reply = await self.call("page.run", op=op, args=args)
        self.context.keep(reply["tab"])
        return reply["value"]

    async def title(self) -> str:
        await self.context.refresh()  # a title can change without an event reaching us in time
        return self.info.title

    async def goto(self, url: str) -> None:
        self.context.keep(await self.call("tab.navigate", url=url))

    async def go_back(self, wait_until: str = "load") -> None:
        self.context.keep(await self.call("tab.back"))

    async def bring_to_front(self) -> None:
        await self.call("tabs.activate")

    async def close(self) -> None:
        await self.call("tabs.close")
        self.context.forget(self.info.tab_id)

    def locator(self, selector: str) -> FirefoxLocator:
        return FirefoxLocator(self, selector)

    def get_by_text(self, text: str) -> _Text:
        return _Text(self, text)

    async def aria_snapshot(
        self, mode: str = "ai", depth: int | None = None, boxes: bool = False
    ) -> str:
        return await self.run("snapshot", target=None, depth=depth, boxes=boxes)

    async def evaluate(self, function: str, target: str | None = None) -> Any:
        text = await self.call("page.evaluate", source=function, target=target)
        return json.loads(text) if text else None

    async def screenshot(
        self, type: str = "png", full_page: bool = False, target: str | None = None
    ) -> bytes:
        data = await self.call("page.screenshot", format=type, full=full_page, target=target)
        return base64.b64decode(data)


class FirefoxLocator:
    """An element of a tab, named by a snapshot ref or a Playwright selector."""

    def __init__(self, page: FirefoxPage, selector: str) -> None:
        self.page = page
        self.selector = selector

    async def _run(self, op: str, **args: Any) -> Any:
        return await self.page.run(op, target=self.selector, **args)

    async def aria_snapshot(
        self, mode: str = "ai", depth: int | None = None, boxes: bool = False
    ) -> str:
        return await self._run("snapshot", depth=depth, boxes=boxes)

    async def click(
        self, button: str = "left", modifiers: Sequence[str] | None = None, count: int = 1
    ) -> None:
        done = await self._run("click", button=button, count=count, modifiers=modifiers or [])
        if done and done.get("chooser"):
            self.page.context.hooks.chooser(FirefoxFileChooser(self.page))

    async def dblclick(self, button: str = "left", modifiers: Sequence[str] | None = None) -> None:
        await self.click(button, modifiers, count=2)

    async def hover(self) -> None:
        await self._run("hover")

    async def fill(self, value: str) -> None:
        await self._run("fill", value=value)

    async def press_sequentially(self, text: str) -> None:
        await self._run("type", text=text)

    async def press(self, key: str) -> None:
        await self._run("press", key=key)

    async def set_checked(self, checked: bool) -> None:
        await self._run("check", checked=checked)

    async def select_option(
        self, values: Sequence[str] | None = None, label: str | None = None
    ) -> None:
        options = (
            [{"label": label}]
            if label is not None
            else [{"valueOrLabel": value} for value in values or []]
        )
        await self._run("select", options=options)

    async def screenshot(self, type: str = "png") -> bytes:
        return await self.page.screenshot(type=type, target=self.selector)

    async def evaluate(self, function: str) -> Any:
        return await self.page.evaluate(function, target=self.selector)

    async def field_info(self) -> list[str]:
        """The document origin, tag and input type of the element, as ``browser_login`` checks."""
        return await self._run("field")


class _Keyboard:
    def __init__(self, page: FirefoxPage) -> None:
        self._page = page

    async def press(self, key: str) -> None:
        await self._page.run("press", target=None, key=key)


class _Text:
    """The elements that show a text. ``first`` is for Playwright's way of waiting for it."""

    def __init__(self, page: FirefoxPage, text: str) -> None:
        self._page = page
        self._text = text
        self.first = self

    async def wait_for(
        self,
        state: str = "visible",
        timeout: float = _WAIT_MS,  # noqa: ASYNC109 (Playwright's name, in milliseconds)
    ) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout / 1000
        while True:
            try:
                count = await self._page.run("shows", text=self._text)
            except chrome_relay.ExtensionError:
                if loop.time() >= deadline:
                    raise
                count = None  # between two documents
            if count is not None and bool(count) == (state == "visible"):
                return
            if loop.time() >= deadline:
                msg = f"timed out waiting for the text {self._text!r} to be {state}"
                raise TimeoutError(msg)
            await asyncio.sleep(_POLL_SECONDS)


class FirefoxFileChooser:
    """A file input that was clicked. Firefox opens no dialog for a script's click."""

    def __init__(self, page: FirefoxPage) -> None:
        self._page = page

    async def set_files(self, paths: Sequence[str]) -> None:
        """Give the input these files of this computer; none cancels."""
        payloads = await asyncio.to_thread(lambda: [_payload(path) for path in paths])
        await self._page.run("files", payloads=payloads)


def _payload(name: str) -> dict[str, Any]:
    """One file as Playwright's ``setInputFiles`` takes it."""
    path = Path(name).expanduser()
    return {
        "name": path.name,
        "mimeType": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
        "buffer": base64.b64encode(path.read_bytes()).decode(),
        "lastModifiedMs": int(path.stat().st_mtime * 1000),
    }
