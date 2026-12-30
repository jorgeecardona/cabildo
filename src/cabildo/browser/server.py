"""The browser MCP server that cabildo ships, built on the Python Playwright package.

Agents call it as ``cabildo-browser``. Each server process starts one visible Chrome on its first
tool call, in a fresh in-memory context seeded from the storage-state file (see ``login``). Two
servers never share a profile, so they never contend for a lock.

The tools keep the names of the npm ``@playwright/mcp`` server. Parameter names are snake_case
(``double_click``, ``full_page``). Not implemented yet: ``browser_drag``, ``browser_drop``,
``browser_find``, ``browser_network_request`` and ``browser_run_code_unsafe``.

There is no headless mode. The browser always runs with a visible window.

With ``Session.own`` the server starts no browser: it drives the person's own Chrome
(``chrome_relay``) or Firefox (``firefox_page``) through the cabildo extension, and sees only the
tabs of the ``cabildo`` tab group.

On the person's Chrome every tool call has a deadline (``within``): Playwright puts no time limit
on ``title``, ``evaluate``, ``new_page`` and the keyboard, so a page that stops answering would
hold the call until the MCP client gives up (#69).
"""

from __future__ import annotations

import asyncio
import contextvars
import fcntl
import functools
import json
import os
import re
import sys
from collections import deque
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

from playwright.async_api import (
    Browser,
    BrowserContext,
    Dialog,
    FileChooser,
    FilePayload,
    Locator,
    Page,
    Playwright,
    async_playwright,
)
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout

from cabildo import config, desktop, metrics, onepassword
from cabildo.browser import chrome_host, chrome_relay, credentials, firefox_page, log, passkeys
from cabildo.browser.blocked import Block, blocked_by
from cabildo.browser.entry import STALE_DAYS, read_storage_state
from cabildo.browser.login import write_state
from cabildo.browser.sizes import DEFAULT_SIZE as _DEFAULT_SIZE
from cabildo.browser.sizes import Size
from cabildo.browser.sizes import parse as parse_size
from cabildo.context import git_project
from cabildo.mcp_stdio import Image, McpServer

_REF = re.compile(r"^(f\d+)?e\d+$")
# Sites with a bot check (Hetzner's Heray) refuse a browser that reports
# ``navigator.webdriver`` or a screen the size of the viewport. The window keeps its real size
# and the real screen; only the automation marks go.
_LAUNCH_ARGS_BASE = ("--disable-blink-features=AutomationControlled",)


def _launch_args(size: Size) -> tuple[str, ...]:
    """Build Chromium launch args with the given window size."""
    return (*_LAUNCH_ARGS_BASE, f"--window-size={size.width},{size.height}")


_NOT_DEFAULT_ARGS = ("--enable-automation",)
_KEEP = 500
_WAIT_MS = 30_000
_STEP_SECONDS = _WAIT_MS / 1000  # Playwright's own limit for one action, such as a click
_TOOL_SECONDS = 60.0  # one tool call on the person's Chrome, before the steps that add time
_CLOSE_SECONDS = 5.0  # for each step of leaving a browser that may not answer
_IDLE_SECONDS = 300.0  # the person's browser is let go after this long with no tool call
_WAIT_FREE_SECONDS = 90.0  # how long a call waits for another agent to let go of the browser
_POLL_SECONDS = 2.0
_VIEW_SECONDS = 3.0  # for the extension to say how Chrome shows the tabs
# Tools that need a page Chrome draws: a hidden window makes them wait for ever.
_NEEDS_DRAWING = (
    "browser_click",
    "browser_type",
    "browser_fill_form",
    "browser_hover",
    "browser_select_option",
    "browser_press_key",
    "browser_take_screenshot",
)
_COPY_BYTES = 50 * 1024 * 1024  # Playwright copies no more than this into a page (#66)
_COPY_SECONDS_PER_MB = 3.0  # time a tool call gets for each MB it copies into a page
# Chrome's answer to DOM.setFileInputFiles when the extension has no access to file URLs.
_NO_FILE_ACCESS = "Not allowed"
_LEVEL = {"error": "error", "warning": "warning", "debug": "debug"}
_RANK = {"error": 0, "warning": 1, "info": 2, "debug": 3}
_CHALLENGE_TITLES = ("just a moment", "attention required! | cloudflare", "verifying you are human")
_CHALLENGE_HOST = "challenges.cloudflare.com"
_CF_COOKIES = ("cf_clearance", "__cf_bm")
_CONCEALED = "<concealed>"
_TEXT_FIELDS = ("INPUT", "TEXTAREA")
# The document origin and kind of the element a login value would go into.
_FIELD_INFO = "el => [el.ownerDocument.location.origin, el.tagName, el.type || '']"

Modifier = Literal["Alt", "Control", "ControlOrMeta", "Meta", "Shift"]
Own = Literal["chrome", "firefox"]  # a browser of the person, driven through the extension
# The deadline of the tool call that runs in this task, when it has one.
_clock: contextvars.ContextVar[asyncio.Timeout | None] = contextvars.ContextVar(
    "_clock", default=None
)


class HintedError(RuntimeError):
    """A tool error that says what to try next. ``__cause__`` is the original error."""


def drawing_hint(views: Sequence[Mapping[str, Any]], url: str | None, tool: str) -> str:
    """What to tell the agent when a call waited, from how Chrome shows the tab. May be "".

    Chrome draws a page only while a person could see it. A call that needs a drawn page, such as
    a click or a screenshot, then waits for ever. ``views`` is the answer of the extension's
    ``tabs.views``; the tab is the one at ``url``, or every shared tab when none matches.
    """
    mine = [v for v in views if v.get("url") == url] or list(views)
    if any(v.get("windowState") == "minimized" for v in mine):
        why = "the Chrome window of the tab is minimized"
    elif any(v.get("active") is False for v in mine):
        why = "the tab is behind another tab of its window"
    elif tool in _NEEDS_DRAWING:
        why = "its window may be covered or on another workspace"
    else:
        return ""
    return (
        f" Chrome draws a page only while a person could see it, and {why}. "
        "Ask the human to bring the Chrome window forward, or act on the page with "
        "browser_evaluate."
    )


class StuckError(RuntimeError):
    """A tool call ran out of time. The message names the part that did not answer (#69)."""


def allow(seconds: float) -> None:
    """Give the running tool call ``seconds`` more, for a step that has its own limit (#69)."""
    clock = _clock.get()
    when = clock.when() if clock else None
    if clock is not None and when is not None:
        clock.reschedule(when + seconds)


@asynccontextmanager
async def off_the_clock() -> AsyncGenerator[None]:
    """Stop the deadline of the running tool call during a step that waits on the human.

    Only for a step that ends by itself, such as ``op``, which has its own time limit (#69).
    """
    clock = _clock.get()
    when = clock.when() if clock else None
    if clock is None or when is None:
        yield
        return
    loop = asyncio.get_running_loop()
    left = when - loop.time()
    clock.reschedule(None)
    try:
        yield
    finally:
        clock.reschedule(loop.time() + left)


@dataclass
class Session:
    """The one browser of this server process. It starts on first use."""

    channel: str = "chrome"
    own: Own | None = None  # drive the person's browser through the extension; start none
    size: Size = field(default_factory=lambda: _DEFAULT_SIZE)
    _relay: chrome_relay.Relay | None = None
    _firefox: firefox_page.FirefoxContext | None = None
    storage_state: Path | None = None
    output_dir: Path = field(default_factory=lambda: Path.home() / ".cache" / "cabildo" / "browser")
    console: deque[tuple[str, str]] = field(default_factory=lambda: deque(maxlen=_KEEP))
    requests: deque[str] = field(default_factory=lambda: deque(maxlen=_KEEP))
    dialog: Dialog | None = None
    chooser: FileChooser | None = None
    current: int = 0
    _start: asyncio.Lock = field(default_factory=asyncio.Lock)
    _pw: Playwright | None = None
    _browser: Browser | None = None
    _context: BrowserContext | None = None
    _state_mtime: float = 0.0  # mtime of the storage-state file the context last loaded
    blocked: Block | None = None  # a refusal by a site that the agent has not been told
    handoff_seconds: float = 120.0  # how long a Cloudflare check waits for the human
    tool_seconds: float = _TOOL_SECONDS  # the deadline of a tool call on the person's Chrome
    idle_seconds: float = _IDLE_SECONDS  # let go of the person's browser after this; 0 never
    wait_seconds: float = _WAIT_FREE_SECONDS  # wait this long for another agent to let go
    poll_seconds: float = _POLL_SECONDS
    logins: Mapping[str, credentials.Credential] = field(default_factory=dict)
    read_secret: Callable[[str], onepassword.Secret] = onepassword.read
    list_logins: Callable[[], list[onepassword.Item]] = onepassword.list_logins
    # Secrets filled by browser_login that are still in the page. Cleared on navigation.
    concealed: set[str] = field(default_factory=set)
    keys: passkeys.Tabs = field(default_factory=passkeys.Tabs)  # passkeys, kept in 1Password
    _login_notice_given: bool = False
    _last_use: float = 0.0  # the loop's clock at the last tool call on the person's browser
    _idle_task: asyncio.Task[None] | None = None
    _released: str = ""  # said once, on the first call after the browser was let go

    def login_notice(self) -> str | None:
        """A line when the saved logins are missing, empty or old. Said once per server (#49)."""
        if self._login_notice_given or self.storage_state is None:
            return None
        self._login_notice_given = True
        saved = read_storage_state(self.storage_state)
        if not saved.exists:
            problem = "there is no saved login file"
        elif saved.empty:
            problem = "the saved login file holds no login"
        elif saved.stale:
            problem = f"the saved logins are {saved.age_days:.0f} days old (over {STALE_DAYS})"
        else:
            return None
        return (
            f"{problem}, so sites that need a login may fail. Ask the human to run "
            "`cabildo browser login`. A login the human makes in this browser can be kept with "
            "browser_save_logins."
        )

    async def context(self) -> BrowserContext:
        """The browser context, started on first use. Parallel first calls start one browser."""
        async with self._start:
            if self.own and self._lost():
                await self.close()  # the browser or the extension went away: connect again
            if self.own:
                self._last_use = asyncio.get_running_loop().time()
            if self._context is None and self.own == "chrome":
                self._context = await self._connect_chrome()
                self._watch_idle()
            elif self._context is None and self.own == "firefox":
                self._context = await self._connect_firefox()
                self._watch_idle()
            elif self._context is None:
                self._pw = await async_playwright().start()
                self._browser = await self._pw.chromium.launch(
                    channel=self.channel,
                    headless=False,
                    args=list(_launch_args(self.size)),
                    ignore_default_args=list(_NOT_DEFAULT_ARGS),
                )
                state = self.storage_state
                self._context = await self._browser.new_context(
                    no_viewport=True,
                    storage_state=str(state) if state and state.is_file() else None,
                )
                self._context.on("page", self._watch)
                self._state_mtime = self._mtime()
            elif not self.own:
                await self._reload_logins(self._context)
            return self._context

    def _lost(self) -> bool:
        """True when the connection to the person's browser ended."""
        ends = (self._browser, self._firefox)
        return any(end is not None and not end.is_connected() for end in ends)

    async def _connect_chrome(self) -> BrowserContext:
        """The context of the person's Chrome: the tabs of this project's tab group."""
        project = git_project()[1]  # a worktree counts as its repo
        name = f"{project} (process {os.getpid()})"
        self._relay = await self._until_free(
            lambda: chrome_relay.Relay.start(name, project=project)
        )
        try:
            self._pw = await async_playwright().start()
            # ``is_local``: Chrome is on this computer, so it can read an upload by its path.
            # Without it Playwright copies the file and refuses more than 50 MB (#66).
            self._browser = await self._pw.chromium.connect_over_cdp(self._relay.url, is_local=True)
        except BaseException:
            await self.close()
            raise
        context = self._browser.contexts[0]
        for page in context.pages:
            self._watch(page)
        context.on("page", self._watch)
        return context

    async def _connect_firefox(self) -> BrowserContext:
        """The context of the person's Firefox: the tabs of the ``cabildo`` tab group."""
        hooks = firefox_page.Hooks(
            console=lambda level, text: self.console.append((level, text)),
            request=self.requests.append,
            chooser=lambda chooser: self._on_chooser(cast("FileChooser", chooser)),
            navigated=self.concealed.clear,
        )
        self._firefox = await self._until_free(
            lambda: firefox_page.FirefoxContext.connect(_client_name(), hooks)
        )
        # It has the part of Playwright's context, pages and locators that the tools use.
        return cast("BrowserContext", self._firefox)

    async def _until_free[T](self, connect: Callable[[], Awaitable[T]]) -> T:
        """``connect()``, tried again while another agent holds the person's browser.

        Waits up to ``wait_seconds``, off the tool call's clock. Any other refusal ends at once.

        Raises:
            ExtensionError: it is not connected, or still in use when the time is up.
        """
        loop = asyncio.get_running_loop()
        started = loop.time()
        first = True
        async with off_the_clock():
            while True:
                try:
                    return await connect()
                except chrome_relay.ExtensionError as exc:
                    if not str(exc).startswith(chrome_host.IN_USE):
                        raise
                    waited = loop.time() - started
                    if first:
                        first = False
                        log.record("waiting", project=Path.cwd().name, why=str(exc))
                    if waited + self.poll_seconds > self.wait_seconds:
                        log.record("gave_up", project=Path.cwd().name, why=str(exc), waited=waited)
                        msg = (
                            f"{exc}. Waited {waited:.0f} s for it. Ask that agent to call "
                            "browser_close, or try again later."
                        )
                        raise chrome_relay.ExtensionError(msg) from None
                await asyncio.sleep(self.poll_seconds)

    def _watch_idle(self) -> None:
        """Start the task that lets go of the person's browser when nobody uses it."""
        if self.idle_seconds > 0 and (self._idle_task is None or self._idle_task.done()):
            self._idle_task = asyncio.get_running_loop().create_task(self._release_when_idle())

    async def _release_when_idle(self) -> None:
        """Leave the person's browser after ``idle_seconds`` with no tool call.

        Another agent can then use it. The next call connects again; tab numbers may change.
        """
        loop = asyncio.get_running_loop()
        while self._context is not None:
            await asyncio.sleep(min(15.0, self.idle_seconds))
            idle = loop.time() - self._last_use
            if self._context is not None and idle >= self.idle_seconds:
                log.record("released_idle", project=Path.cwd().name, idle=idle)
                self._released = (
                    f"The browser was let go after {idle / 60:.0f} minutes with no call, so "
                    "another agent could use it, and was opened again. Tab numbers may have "
                    "changed: call browser_tabs to list them."
                )
                await self.close()
                return

    def take_release_note(self) -> str:
        """The note about a browser that was let go, once; then ""."""
        said, self._released = self._released, ""
        return said

    def current_url(self) -> str | None:
        """The address of the current tab, or None when there is no browser."""
        pages = self._context.pages if self._context is not None else []
        return pages[self.current].url if 0 <= self.current < len(pages) else None

    async def window_views(self) -> list[dict[str, Any]]:
        """How the person's Chrome shows each shared tab, from the extension. [] if unknown."""
        relay = self._relay
        if relay is None:
            return []
        try:
            found = await asyncio.wait_for(relay.extension.quick("tabs.views"), _VIEW_SECONDS)
        except (chrome_relay.ExtensionError, TimeoutError):
            return []  # an older extension has no such command
        return [v for v in found if isinstance(v, dict)] if isinstance(found, list) else []

    async def stuck(self) -> chrome_relay.Stuck:
        """Which part between this server and the page in the person's Chrome does not answer."""
        if self._relay is None:
            return chrome_relay.Stuck(chrome_relay.Part.HOST)
        return await self._relay.stuck()

    def redact(self, text: str) -> str:
        """``text`` with every concealed secret replaced, longest first."""
        for value in sorted(self.concealed, key=len, reverse=True):
            text = text.replace(value, _CONCEALED)
        return text

    def _mtime(self) -> float:
        state = self.storage_state
        try:
            return state.stat().st_mtime if state else 0.0
        except OSError:
            return 0.0

    async def _reload_logins(self, context: BrowserContext) -> None:
        """Add the cookies of a newer storage-state file to the running browser.

        ``cabildo browser login`` rewrites the file; without this, a browser started before
        the login stays logged out until its MCP server restarts.
        """
        mtime = self._mtime()
        if not self.storage_state or mtime <= self._state_mtime:
            return
        self._state_mtime = mtime
        try:
            cookies = json.loads(self.storage_state.read_text()).get("cookies", [])
        except (OSError, ValueError):
            return
        if cookies:
            await context.add_cookies(cookies)

    async def pages(self) -> list[Page]:
        """The open tabs. Opens one when there is none."""
        context = await self.context()
        if not context.pages:
            await context.new_page()
        return context.pages

    def ensure_no_dialog(self) -> None:
        """Raise when a dialog is open: the page cannot answer until it is handled."""
        if self.dialog is not None:
            raise DialogOpenError(dialog_message(self.dialog))

    async def page(self) -> Page:
        """The current tab. Raises ``DialogOpenError`` while a dialog is open."""
        self.ensure_no_dialog()
        pages = await self.pages()
        self.current = min(self.current, len(pages) - 1)
        return pages[self.current]

    def _watch(self, page: Page) -> None:
        """Record the console, requests, dialogs and file choosers of a tab."""
        page.on("console", lambda m: self.console.append((_LEVEL.get(m.type, "info"), m.text)))
        page.on("pageerror", lambda e: self.console.append(("error", str(e))))
        page.on(
            "response",
            lambda r: self.requests.append(f"[{r.request.method}] {r.url} => {r.status}"),
        )
        page.on("response", self._on_response)
        page.on("dialog", self._on_dialog)
        page.on("filechooser", self._on_chooser)
        page.on("framenavigated", self._on_navigated)

    def _on_response(self, response: Any) -> None:
        """Note a refusal by the site and tell the person at once."""
        request = response.request
        try:
            page = request.is_navigation_request() and response.frame.parent_frame is None
        except PlaywrightError:  # a service worker's request has no frame
            page = False
        found = blocked_by(response.url, response.status, page=page, headers=response.headers)
        if found is None or found == self.blocked:
            return
        self.blocked = found
        log.record("blocked", project=Path.cwd().name, why=found.what())
        desktop.notify("Finish this by hand", f"{found.what()}. The tab is yours.", urgent=True)

    async def hand_over(self) -> str:
        """The note about a refusal not yet told to the agent, or "".

        The tab comes to the front. In the person's browser the agent also lets go of it.
        """
        found, self.blocked = self.blocked, None
        if found is None:
            return ""
        pages = self._context.pages if self._context is not None else []
        if pages:
            with suppress(PlaywrightError, chrome_relay.ExtensionError, TimeoutError):
                await asyncio.wait_for(
                    pages[min(self.current, len(pages) - 1)].bring_to_front(), _VIEW_SECONDS
                )
        if self.own:
            await self.close()
        return found.note()

    def _on_navigated(self, frame: Any) -> None:
        # The form was sent or the page left: the secret is no longer in this document.
        if frame.parent_frame is None:
            self.concealed.clear()
            self.keys.navigated(frame.page, frame.url)

    def _on_dialog(self, dialog: Dialog) -> None:
        self.dialog = dialog

    def _on_chooser(self, chooser: FileChooser) -> None:
        self.chooser = chooser

    async def close(self) -> None:
        """Close the browser. The next tool call starts a new one.

        With ``own`` it only disconnects: the person's browser and its tabs stay.

        A browser that is already gone (crashed or reaped) does not stop the reset.
        A new passkey that is not stored yet is stored first. The relay closes first and each
        later step has a time limit, so a Chrome that does not answer cannot hold this (#69).
        """
        task, self._idle_task = self._idle_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        if warning := await self.keys.close():
            print(f"cabildo-browser: {warning}", file=sys.stderr)
        browser, pw, relay, firefox = self._browser, self._pw, self._relay, self._firefox
        self._pw = self._browser = self._context = self._relay = self._firefox = None
        self.current = 0
        self.dialog = self.chooser = None
        self.concealed.clear()
        if relay is not None:
            await relay.close()  # Playwright then sees a closed browser and drops what it awaits
        with suppress(PlaywrightError, TimeoutError):
            if browser is not None:
                await asyncio.wait_for(browser.close(), _CLOSE_SECONDS if relay else None)
        with suppress(PlaywrightError, TimeoutError):
            if pw is not None:
                await asyncio.wait_for(pw.stop(), _CLOSE_SECONDS if relay else None)
        if firefox is not None:
            await firefox.close()


async def within[T](session: Session, name: str, work: Awaitable[T]) -> T:
    """The result of ``work``, the body of the tool ``name``, under the tool call's deadline.

    Only on the person's Chrome. The deadline is ``Session.tool_seconds``; a step with its own
    limit adds it with ``allow``. When it passes, the session leaves Chrome, so the next call
    connects again.

    Raises:
        StuckError: the deadline passed. It names the part that did not answer.
    """
    if session.own != "chrome":
        return await work
    loop = asyncio.get_running_loop()
    started = loop.time()
    clock = asyncio.timeout(session.tool_seconds)
    token = _clock.set(clock)
    try:
        async with clock:
            return await work
    except TimeoutError:
        if not clock.expired():
            raise
        waited = round(loop.time() - started, 1)
        stuck = await session.stuck()
        views = await session.window_views()
        hint = drawing_hint(views, session.current_url(), name)
        log.record(
            "stuck",
            tool=name,
            project=Path.cwd().name,
            part=stuck.part.value,
            waited=waited,
            views=views,
        )
        await session.close()
        msg = f"{name} got no answer in {waited:g} s. {stuck.message()}{hint}"
        raise StuckError(msg) from None
    finally:
        _clock.reset(token)


async def give_files(chooser: FileChooser, paths: Sequence[str]) -> bool:
    """Give ``chooser`` the files at ``paths``. Returns False when Chrome did not take them.

    Chrome reads each file by its path, so the size has no limit. The person's Chrome refuses a
    path while the extension has no access to file URLs. Then the files are copied into the
    page, which Playwright does for up to 50 MB in total. Larger files, and folders, are not
    given (#66).
    """
    try:
        await chooser.set_files(paths)
    except PlaywrightError as exc:
        if _NO_FILE_ACCESS not in str(exc):
            raise
    else:
        return True
    files = [Path(p) for p in paths]
    if any(not f.is_file() for f in files):
        return False
    size = sum(f.stat().st_size for f in files)
    if size > _COPY_BYTES:
        return False
    # The copy goes through the extension in small messages: about 1 s for each MB, measured.
    allow(_STEP_SECONDS + _COPY_SECONDS_PER_MB * size / 2**20)
    payloads = [
        FilePayload(name=f.name, mimeType="", buffer=await asyncio.to_thread(f.read_bytes))
        for f in files
    ]
    await chooser.set_files(payloads)
    return True


def no_file_access(extension: str | None) -> str:
    """What ``browser_file_upload`` answers when ``give_files`` gave nothing (#66).

    Args:
        extension: the version of the cabildo extension. None for one before 0.0.2, which does
            not report its version and for which Chrome shows no file access setting.
    """
    said = (
        "refused: Chrome did not let the cabildo extension give the page a file by its path, "
        "and only files of up to 50 MB in total can be copied into the page. "
    )
    turn_on = 'open Details of the cabildo extension and turn on "Allow access to file URLs"'
    again = " Then click the file field again and retry."
    if extension is None:
        return (
            f"{said}This Chrome has a cabildo extension older than 0.0.2, which has no setting "
            "for it. Ask the human to open chrome://extensions, turn on Developer mode and "
            f"press Update, then to {turn_on}.{again}"
        )
    return f"{said}Ask the human to open chrome://extensions, then to {turn_on}.{again}"


def _client_name() -> str:
    """What the extension's popup shows while this server uses the browser."""
    return f"{Path.cwd().name} (process {os.getpid()})"


def is_challenge(title: str, frame_urls: list[str]) -> bool:
    """Return True when the page is a Cloudflare bot check that waits for a human."""
    lowered = title.strip().lower()
    if any(lowered.startswith(t) for t in _CHALLENGE_TITLES):
        return True
    return any(_CHALLENGE_HOST in url for url in frame_urls)


def merge_cf_cookies(state: dict[str, Any], cookies: list[dict[str, Any]]) -> dict[str, Any]:
    """Return ``state`` with the Cloudflare cookies from ``cookies`` added or replaced.

    Only ``cf_clearance`` and ``__cf_bm`` are taken: the handoff saves what the human earned
    on the check, nothing else from the agent's session.
    """
    fresh = [c for c in cookies if c.get("name") in _CF_COOKIES]
    keys = {(c["name"], c.get("domain"), c.get("path")) for c in fresh}
    kept = [
        c
        for c in state.get("cookies", [])
        if (c.get("name"), c.get("domain"), c.get("path")) not in keys
    ]
    return {**state, "cookies": kept + fresh, "origins": state.get("origins", [])}


def _host_matches(host: str, domains: Sequence[str]) -> bool:
    """True when ``host`` is one of ``domains`` or a subdomain of one."""
    host = host.lstrip(".").lower()
    return any(host == d or host.endswith("." + d) for d in domains)


def normalize_domains(domains: Sequence[str]) -> list[str]:
    """``https://www.Example.com/x`` and ``.example.com`` both become a bare lowercase host."""
    out: list[str] = []
    for raw in domains:
        host = raw.strip().lower().split("://")[-1].split("/")[0].split(":")[0].lstrip(".")
        if host and host not in out:
            out.append(host)
    return out


def merge_logins(
    saved: dict[str, Any], fresh: dict[str, Any], domains: Sequence[str]
) -> dict[str, Any]:
    """``saved`` with the cookies and origins of ``domains`` taken from ``fresh``.

    A cookie is replaced by the one with the same name, domain and path; every other saved entry
    is kept, so one browser's save never removes the logins another one made (#49).
    """
    cookies = [
        c for c in fresh.get("cookies", []) if _host_matches(str(c.get("domain", "")), domains)
    ]
    keys = {(c["name"], c.get("domain"), c.get("path")) for c in cookies}
    kept = [
        c
        for c in saved.get("cookies", [])
        if (c.get("name"), c.get("domain"), c.get("path")) not in keys
    ]
    origins = [
        o
        for o in fresh.get("origins", [])
        if _host_matches(str(o.get("origin", "")).split("://")[-1].split(":")[0], domains)
    ]
    seen = {o.get("origin") for o in origins}
    kept_origins = [o for o in saved.get("origins", []) if o.get("origin") not in seen]
    return {**saved, "cookies": kept + cookies, "origins": kept_origins + origins}


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """An exclusive lock beside ``path``: several browsers run at once, each may save."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


async def save_logins(session: Session, domains: Sequence[str]) -> str:
    """Merge this browser's logins for ``domains`` into the saved login file."""
    path = session.storage_state
    hosts = normalize_domains(domains)
    if not hosts:
        return "Name at least one domain, for example `splitwise.com`."
    if path is None:
        return "No storage-state file is set for this server: nothing to save to."
    if session._context is None:
        return "This browser has not been used yet: there is no login to save."
    fresh: dict[str, Any] = dict(await session._context.storage_state())
    with _locked(path):
        try:
            current = json.loads(path.read_text()) if path.is_file() else {}
        except (OSError, ValueError):
            current = {}
        merged = merge_logins(current, fresh, hosts)
        added = sum(
            1 for c in fresh.get("cookies", []) if _host_matches(str(c.get("domain", "")), hosts)
        )
        if added == 0:
            return f"No cookie for {', '.join(hosts)} in this browser: nothing saved."
        write_state(path, merged)
    session._state_mtime = session._mtime()
    return f"Saved {added} cookie(s) for {', '.join(hosts)} to {path}."


async def _on_challenge(page: Page) -> bool:
    title = await page.title()
    return is_challenge(title, [f.url for f in page.frames])


async def handoff(session: Session, page: Page) -> str:
    """Ask the human to pass a Cloudflare check in the visible window, then keep its cookie.

    Returns a line for the agent. The agent never clicks the check itself.
    """
    host = page.url.split("/")[2] if "://" in page.url else page.url
    allow(session.handoff_seconds)
    with suppress(PlaywrightError):
        await page.bring_to_front()
    desktop.notify(
        "Cloudflare check",
        f"An agent browser is stopped on {host}. Pass the check in its window.",
        urgent=True,
    )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + session.handoff_seconds
    while loop.time() < deadline:
        await asyncio.sleep(1)
        with suppress(PlaywrightError):
            if not await _on_challenge(page):
                return "Cloudflare check passed by the human. " + await _save_cf(session)
    return (
        f"blocked by a Cloudflare check on {host}: nobody passed it in "
        f"{session.handoff_seconds:.0f}s. Ask the human to pass it, then navigate again."
    )


async def _save_cf(session: Session) -> str:
    if session.own:
        return "The cookie stays in your browser."
    path = session.storage_state
    if path is None or session._context is None:
        return "No storage-state file: the cookie lasts until this browser closes."
    try:
        current = json.loads(path.read_text()) if path.is_file() else {}
    except (OSError, ValueError):
        current = {}
    cookies = [dict(c) for c in await session._context.cookies()]
    write_state(path, merge_cf_cookies(current, cookies))
    session._state_mtime = session._mtime()
    return f"Saved its cookie to {path}."


class DialogOpenError(RuntimeError):
    """A dialog is open. The message says what it is and which tool answers it."""


def dialog_message(dialog: Any) -> str:
    """What to tell the agent while a dialog is open."""
    return (
        f"a {dialog.type} dialog is open: {dialog.message!r}. "
        "Call browser_handle_dialog before anything else."
    )


def next_current(current: int, closed: int, remaining: int) -> int:
    """The current tab index after tab ``closed`` was closed, with ``remaining`` tabs left."""
    if closed < current:
        current -= 1
    return max(0, min(current, remaining - 1))


def locate(page: Page, target: str) -> Locator:
    """The element for ``target``: a ref from the snapshot such as ``e12``, or a selector."""
    return page.locator(f"aria-ref={target}" if _REF.match(target) else target)


async def state(session: Session) -> str:
    """The page state that most tools return: URL, title and the snapshot."""
    if session.dialog is not None:
        return dialog_message(session.dialog)
    page = await session.page()
    notes = []
    if await _on_challenge(page):
        notes.append(await handoff(session, page))
    if notice := session.login_notice():
        notes.append(notice)
    if released := session.take_release_note():
        notes.append(released)
    note = "".join(f"### Note\n{n}\n" for n in notes)
    snapshot = await page.aria_snapshot(mode="ai")
    return session.redact(
        f"{note}### Page\n- URL: {page.url}\n- Title: {await page.title()}\n"
        f"### Snapshot\n```yaml\n{snapshot}\n```"
    )


def build(session: Session) -> McpServer:
    """The MCP server with every tool bound to ``session``."""

    @asynccontextmanager
    async def lifespan(_app: McpServer) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            await session.close()

    mcp = McpServer(
        f"cabildo-{session.own or 'browser'}", lifespan=lifespan, on_call=metrics.record_call
    )

    def tool[**P, R](fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
        """Register ``fn`` as a tool that runs under the deadline of ``within`` (#69)."""

        @functools.wraps(fn)
        async def limited(*args: P.args, **kwargs: P.kwargs) -> R:
            try:
                result = await within(session, fn.__name__, fn(*args, **kwargs))
                # A screenshot has no text to add to: the next call tells it.
                if isinstance(result, str) and (note := await session.hand_over()):
                    return cast("R", f"### Note\n{note}\n{result}")
                return result
            except StuckError:
                raise  # ``within`` logged it
            except Exception as exc:
                text = session.redact(str(exc))
                views: list[dict[str, Any]] = []
                if session.own == "chrome" and isinstance(exc, PlaywrightTimeout):
                    views = await session.window_views()
                log.record(
                    "tool_error",
                    tool=fn.__name__,
                    project=Path.cwd().name,
                    own=session.own or "",
                    error=text,
                    views=views,
                )
                hint = drawing_hint(views, session.current_url(), fn.__name__) if views else ""
                if hint:
                    msg = f"{text}{hint}"
                    raise HintedError(msg) from exc
                raise

        mcp.tool()(limited)
        return fn

    @tool
    async def browser_navigate(url: str) -> str:
        """Navigate to a URL."""
        page = await session.page()
        before = page.url
        try:
            await page.goto(url)
        except PlaywrightTimeout:
            # A payment page can keep loading for ever. Show it when it is there.
            if page.url in (before, "about:blank"):
                raise
            return (
                "### Note\nThe page did not finish loading in 30 s. This is what it shows now; "
                "call browser_snapshot again if it is incomplete.\n" + await state(session)
            )
        return await state(session)

    @tool
    async def browser_save_logins(domains: list[str]) -> str:
        """Keep this browser's logins for the named sites in the saved login file.

        Use it after the human has logged in here, two-step verification included, so later
        browsers start logged in. Name each site by its domain, for example `splitwise.com`.
        Only cookies of those domains and their subdomains are saved; nothing else is touched.
        """
        if session.own:
            return (
                f"nothing to save: this is your own {session.own.title()}, which keeps its logins"
            )
        return await save_logins(session, domains)

    @tool
    async def browser_navigate_back() -> str:
        """Go back to the previous page."""
        page = await session.page()
        # The person's Chrome keeps left pages in memory (Playwright's own Chrome does not).
        # A page restored from there fires no load event, so wait only for the new address.
        await page.go_back(wait_until="commit" if session.own == "chrome" else "load")
        return await state(session)

    @tool
    async def browser_snapshot(
        target: str | None = None,
        depth: int | None = None,
        boxes: bool = False,
        filename: str | None = None,
    ) -> str:
        """Capture the accessibility snapshot of the page. Better than a screenshot."""
        page = await session.page()
        if target:
            text = await locate(page, target).aria_snapshot(mode="ai", depth=depth, boxes=boxes)
        else:
            text = await page.aria_snapshot(mode="ai", depth=depth, boxes=boxes)
        if filename:
            return _save_text(session, filename, text)
        return text

    @tool
    async def browser_click(
        target: str,
        element: str | None = None,
        button: Literal["left", "right", "middle"] = "left",
        double_click: bool = False,
        modifiers: list[Modifier] | None = None,
    ) -> str:
        """Click an element. ``target`` is a ref from the snapshot or a selector."""
        page = await session.page()
        loc = locate(page, target)
        if double_click:
            await loc.dblclick(button=button, modifiers=modifiers)
        else:
            await loc.click(button=button, modifiers=modifiers)
        return await state(session)

    @tool
    async def browser_type(
        target: str,
        text: str,
        element: str | None = None,
        submit: bool = False,
        slowly: bool = False,
    ) -> str:
        """Type text into an editable element."""
        page = await session.page()
        loc = locate(page, target)
        allow(_STEP_SECONDS * submit)
        if slowly:
            await loc.press_sequentially(text)
        else:
            await loc.fill(text)
        if submit:
            await loc.press("Enter")
        return await state(session)

    @tool
    async def browser_fill_form(fields: list[dict[str, str]]) -> str:
        """Fill several form fields. Each field has target, name, type and value.

        ``type`` is textbox, checkbox, radio, combobox or slider.
        """
        page = await session.page()
        allow(_STEP_SECONDS * max(0, len(fields) - 1))
        for item in fields:
            loc = locate(page, item["target"])
            kind, value = item["type"], item["value"]
            if kind in {"checkbox", "radio"}:
                await loc.set_checked(value.lower() == "true")
            elif kind == "combobox":
                await loc.select_option(label=value)
            else:
                await loc.fill(value)
        return await state(session)

    @tool
    async def browser_login(
        site: str | None = None,
        username_target: str | None = None,
        password_target: str | None = None,
        otp_target: str | None = None,
        submit: bool = False,
    ) -> str:
        """Fill a login form from 1Password. The secret never comes back to you.

        Leave ``site`` out: the login is the 1Password item whose website is this page's origin.
        If several items match, the answer lists them; call again with ``site`` set to the title
        of one. ``site`` can also be a name from the human's ``[browser.login.<site>]`` config.
        The fields are snapshot refs, and each one is optional: give only the fields on the page.
        A site that asks for the one-time code on a second page needs a second call with only
        ``otp_target``. Nothing is read or filled unless the page and the field are on the
        login's origin. Set ``submit`` to press Enter in the last field filled.
        """
        return await login(session, site, username_target, password_target, otp_target, submit)

    @tool
    async def browser_passkey_register() -> str:
        """Get ready to create a passkey on this page, kept in 1Password. Only when asked to.

        Call it on the site's security settings page, signed in, before you click the button that
        adds a passkey: the human must have asked for a passkey for this site. cabildo stores the
        new passkey in 1Password when the site creates it. The private key never comes back to you.
        """
        return await passkey_step(session, session.keys.register)

    @tool
    async def browser_passkey_save() -> str:
        """Confirm that the new passkey is in 1Password, or try again to store it.

        Call it after the site says the passkey was added.
        """
        if session.own:
            return _own_refusal(session.own)
        return await session.keys.save()

    @tool
    async def browser_passkey_login(site: str | None = None) -> str:
        """Load this site's passkey from 1Password, to sign in. The key never comes back to you.

        Call it on the sign-in page, then click the button that signs in with a passkey. Only the
        passkey stored for this page's origin can be loaded, and it is removed when the tab leaves
        that origin. If several are stored, the answer lists them; call again with ``site`` set to
        the title of one.
        """
        return await passkey_step(session, lambda page: session.keys.login(page, site))

    @tool
    async def browser_press_key(key: str) -> str:
        """Press a key such as ``ArrowLeft`` or ``Enter``."""
        page = await session.page()
        await page.keyboard.press(key)
        return await state(session)

    @tool
    async def browser_hover(target: str, element: str | None = None) -> str:
        """Hover over an element."""
        page = await session.page()
        await locate(page, target).hover()
        return await state(session)

    @tool
    async def browser_select_option(
        target: str, values: list[str], element: str | None = None
    ) -> str:
        """Select options in a dropdown."""
        page = await session.page()
        await locate(page, target).select_option(values)
        return await state(session)

    @tool
    async def browser_take_screenshot(
        target: str | None = None,
        element: str | None = None,
        type: Literal["png", "jpeg"] = "png",
        filename: str | None = None,
        full_page: bool = False,
    ) -> Image | str:
        """Take a screenshot. To act on the page, use browser_snapshot."""
        page = await session.page()
        if target:
            data = await locate(page, target).screenshot(type=type)
        else:
            data = await page.screenshot(type=type, full_page=full_page)
        if filename:
            return _save_bytes(session, filename, data)
        return Image(data=data, format=type)

    @tool
    async def browser_evaluate(
        function: str,
        target: str | None = None,
        element: str | None = None,
        filename: str | None = None,
    ) -> str:
        """Evaluate a JavaScript function on the page, or on an element when ``target`` is set."""
        if session.concealed:
            return (
                "refused: a login secret is in the page. Submit the form or navigate first: "
                "script could read it."
            )
        page = await session.page()
        if target:
            result: Any = await locate(page, target).evaluate(function)
        else:
            result = await page.evaluate(function)
        text = json.dumps(result, default=str, indent=2)
        if filename:
            return _save_text(session, filename, text)
        return text

    @tool
    async def browser_wait_for(
        time: float | None = None, text: str | None = None, text_gone: str | None = None
    ) -> str:
        """Wait for text to appear, text to disappear, or a number of seconds."""
        page = await session.page()
        allow((time or 0) + _STEP_SECONDS * (bool(text) + bool(text_gone)))
        if time:
            await asyncio.sleep(time)
        if text:
            await page.get_by_text(text).first.wait_for(state="visible", timeout=_WAIT_MS)
        if text_gone:
            await page.get_by_text(text_gone).first.wait_for(state="hidden", timeout=_WAIT_MS)
        return await state(session)

    @tool
    async def browser_tabs(
        action: Literal["list", "new", "close", "select"],
        index: int | None = None,
        url: str | None = None,
    ) -> str:
        """List, create, close or select a tab."""
        context = await session.context()
        pages = await session.pages()
        if action == "new":
            page = await context.new_page()
            if url:
                await page.goto(url)
            session.current = len(context.pages) - 1
        elif action == "close":
            at = session.current if index is None else index
            if not 0 <= at < len(pages):
                return f"no tab {at}: there are {len(pages)}"
            await pages[at].close()
            session.current = next_current(session.current, at, len(context.pages))
        elif action == "select":
            if index is None or not 0 <= index < len(pages):
                return f"select needs an index from 0 to {len(pages) - 1}"
            session.current = index
            await pages[index].bring_to_front()
        listing = []
        for i, page in enumerate(await session.pages()):
            mark = " (current)" if i == session.current else ""
            listing.append(f"- {i}:{mark} [{await page.title()}]({page.url})")
        return "\n".join(listing)

    @tool
    async def browser_console_messages(
        level: Literal["error", "warning", "info", "debug"] = "info",
    ) -> str:
        """Console messages since the browser started, at ``level`` or more severe."""
        return session.redact(
            "\n".join(
                f"[{lvl.upper()}] {text}"
                for lvl, text in session.console
                if _RANK[lvl] <= _RANK[level]
            )
        )

    @tool
    async def browser_network_requests(static: bool = False) -> str:
        """Responses seen since the browser started. Static files are left out by default."""
        skip = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".css", ".js", ".woff", ".woff2", ".ico")
        return session.redact(
            "\n".join(
                r
                for r in session.requests
                if static or not r.split(" ")[1].split("?")[0].endswith(skip)
            )
        )

    @tool
    async def browser_handle_dialog(accept: bool, prompt_text: str | None = None) -> str:
        """Accept or dismiss the open dialog."""
        if session.own == "firefox":
            return "refused: no extension can answer a Firefox dialog. Ask the human to close it."
        dialog = session.dialog
        if dialog is None:
            return "no dialog is open"
        session.dialog = None
        if accept:
            await dialog.accept(prompt_text)
        else:
            await dialog.dismiss()
        return await state(session)

    @tool
    async def browser_file_upload(paths: list[str] | None = None) -> str:
        """Give the open file chooser these files, or cancel it when ``paths`` is empty."""
        chooser = session.chooser
        if chooser is None:
            return "no file chooser is open"
        session.chooser = None
        if await give_files(chooser, paths or []):
            return await state(session)
        relay = session._relay
        info = await relay.extension.quick("info") if relay else {}
        return no_file_access(info.get("extension"))

    @tool
    async def browser_resize(width: int = 0, height: int = 0, size: str = "") -> str:
        """Resize the browser viewport.

        Pass ``width`` and ``height`` for an exact size, or pass ``size`` for a preset.
        When ``size`` is set it takes precedence over ``width`` and ``height``.

        Presets: iphone-se (375x667), iphone-15 (393x659), iphone-15-pro-max (430x739),
        pixel-7 (412x839), galaxy-s23 (360x780), ipad-mini (768x1024), ipad (768x1024),
        ipad-pro-11 (834x1194), ipad-pro-13 (1024x1366), laptop-13 (1470x956),
        laptop-14 (1512x982), laptop-15 (1536x864), laptop-16 (1728x1117),
        default (1280x800), desktop (1920x1080), wide (2560x1440).
        Append ``-landscape`` to any phone or tablet preset to swap width and height.
        Short aliases: phone, tablet, laptop.
        Pass ``WIDTHxHEIGHT`` (for example ``1280x800``) for a custom size.

        Not available on your own Chrome or Firefox (``--chrome`` / ``--firefox``): those
        windows keep their own size.
        """
        if session.own:
            return f"refused: this is your own {session.own.title()}, which keeps its size"
        if size:
            try:
                s = parse_size(size)
            except ValueError as exc:
                return str(exc)
            width, height = s.width, s.height
        page = await session.page()
        await page.set_viewport_size({"width": width, "height": height})
        return await state(session)

    @tool
    async def browser_close() -> str:
        """Close the browser. The next call opens a new one."""
        warning = await session.keys.close()
        await session.close()
        return f"browser closed. {warning}" if warning else "browser closed"

    return mcp


async def _check_field(
    cred: credentials.Credential, loc: Locator, *, password: bool, otp: bool = False
) -> None:
    """Raise unless ``loc`` is a text field of the right kind in a document on the origin."""
    found: object = loc
    if isinstance(found, firefox_page.FirefoxLocator):  # its page may forbid scripts from text
        origin, tag, kind = await found.field_info()
    else:
        origin, tag, kind = await loc.evaluate(_FIELD_INFO)
    credentials.check_origin(cred, origin)
    if tag not in _TEXT_FIELDS:
        msg = "the target is not a text field"
        raise credentials.CredentialError(msg)
    if password and kind != "password":
        msg = "the password target is not a password field"
        raise credentials.CredentialError(msg)
    if not (password or otp) and kind == "password":
        msg = "the username target is a password field"
        raise credentials.CredentialError(msg)


async def _resolve(session: Session, site: str | None, url: str) -> credentials.Credential | str:
    """The login to fill on the page at ``url``, or ``refused: ...``.

    Order: the human's table (by name, or by the page's origin), then 1Password items whose
    website URL is the page's origin. With ``site`` set and not in the table, it picks among
    those items by title. The agent never passes a reference.
    """
    configured = ", ".join(sorted(session.logins)) or "none"
    if site and site.startswith(onepassword.REF_PREFIX):
        return f"refused: no login for {site!r}. Configured sites: {configured}"
    if site and site in session.logins:
        return session.logins[site]
    if not site:
        here = credentials.at_origin(session.logins, url)
        if len(here) == 1:
            return here[0]
        if here:
            names = ", ".join(c.site for c in here)
            return f"refused: several configured logins match this page: {names}. Give site."
    try:
        async with off_the_clock():
            items = await asyncio.to_thread(session.list_logins)
    except onepassword.OpError as exc:
        return f"refused: could not read from 1Password: {exc}"
    found = credentials.discover(items, url)
    if site:
        found = [i for i in found if i.title.casefold() == site.casefold()]
    if not found:
        what = f"called {site!r} " if site else ""
        return (
            f"refused: no 1Password Login {what}has this page's origin as its website. "
            f"Configured sites: {configured}"
        )
    if len(found) > 1:
        names = "; ".join(f"{i.title} ({i.vault})" for i in found)
        return f"refused: several 1Password logins match this page: {names}. Give site=<title>."
    try:
        return credentials.from_item(found[0], url)
    except credentials.CredentialError as exc:
        return f"refused: {exc}"


async def login(
    session: Session,
    site: str | None,
    username_target: str | None,
    password_target: str | None,
    otp_target: str | None,
    submit: bool,
) -> str:
    """Fill the fields of the login form on the page. Returns the page state, or ``refused: ...``.

    Each target is optional, so a login that spans two pages is two calls. At least one is needed.

    The origin of the page and of each field is checked before ``op`` reads a secret, and again
    just before each fill. The password and the code are concealed from every tool result until
    the page navigates.
    """
    page = await session.page()
    resolved = await _resolve(session, site, page.url)
    if isinstance(resolved, str):
        return resolved
    cred = resolved
    if otp_target and not cred.otp:
        return f"refused: {cred.site} has no otp reference"
    if not (username_target or password_target or otp_target):
        return "refused: give at least one of username_target, password_target, otp_target"
    # (target, reference, is_password, is_otp), in the order the fields are filled
    plan: list[tuple[str, str, bool, bool]] = []
    if username_target:
        plan.append((username_target, cred.username, False, False))
    if password_target:
        plan.append((password_target, cred.password, True, False))
    if otp_target and cred.otp:
        plan.append((otp_target, cred.otp, False, True))
    try:
        credentials.check_origin(cred, page.url)
        for target, _ref, is_password, is_otp in plan:
            await _check_field(cred, locate(page, target), password=is_password, otp=is_otp)
        # op can wait on a human (unlock, biometrics), so the page may have moved by now.
        async with off_the_clock():
            values = [await asyncio.to_thread(session.read_secret, ref) for _t, ref, _p, _o in plan]
        allow(_STEP_SECONDS * (len(plan) - 1 + submit))
        for (target, _ref, is_password, is_otp), secret in zip(plan, values, strict=True):
            loc = locate(page, target)
            credentials.check_origin(cred, page.url)
            await _check_field(cred, loc, password=is_password, otp=is_otp)
            if is_password or is_otp:
                session.concealed.add(secret.reveal())
            await loc.fill(secret.reveal())
    except credentials.CredentialError as exc:
        return f"refused: {exc}"
    except onepassword.OpError as exc:
        return f"refused: could not read from 1Password: {exc}"
    if submit:
        await locate(page, plan[-1][0]).press("Enter")
    return f"filled {cred.site} from 1Password\n{await state(session)}"


def _own_refusal(own: Own) -> str:
    return (
        f"refused: this is your own {own.title()}. cabildo's passkeys are only for the agent "
        "browser; sign in here yourself."
    )


async def passkey_step(session: Session, step: Callable[[Page], Awaitable[str]]) -> str:
    """Run one passkey step on the current tab. Returns its answer, or ``refused: ...``."""
    if session.own:
        return _own_refusal(session.own)
    page = await session.page()
    try:
        return await step(page)
    except passkeys.PasskeyError as exc:
        return f"refused: {exc}"
    except onepassword.OpError as exc:
        return f"refused: 1Password: {exc}"
    except PlaywrightError as exc:
        return f"refused: the browser: {exc.message.splitlines()[0]}"


def _save_text(session: Session, filename: str, text: str) -> str:
    """Write ``text`` under the output directory and say where."""
    return _save_bytes(session, filename, text.encode())


def _save_bytes(session: Session, filename: str, data: bytes) -> str:
    """Write ``data`` under the output directory. A name that leaves the directory is refused."""
    root = session.output_dir.resolve()
    target = (root / filename).resolve()
    if root not in target.parents:
        return f"refused: {filename} is outside {root}"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return f"saved {target}"


def serve(session: Session) -> int:
    """Run the server on stdio until the client closes it.

    The login table is read from the machine-wide config unless the session already has one.
    """
    session.keys.store = passkeys.Store(vault=config.browser_passkey_vault())
    session.idle_seconds = config.browser_number("idle_release_seconds", session.idle_seconds)
    session.wait_seconds = config.browser_number("wait_seconds", session.wait_seconds)
    if not session.logins:
        table = credentials.load(config.browser_login_tables())
        session.logins = table.by_site
        for problem in table.problems:
            print(f"cabildo-browser: skipped login {problem}", file=sys.stderr)
    build(session).run()
    return 0
