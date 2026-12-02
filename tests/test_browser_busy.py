"""A busy Chrome is waited for, an idle one is let go, a hidden window is explained, errors logged."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
from playwright.async_api import TimeoutError as PlaywrightTimeout

from cabildo import config
from cabildo.browser import chrome_host, chrome_relay, log, server
from cabildo.mcp_stdio import McpServer, ToolError

BUSY = f"{chrome_host.IN_USE} crm (process 7)"


def lines() -> list[dict[str, Any]]:
    return [json.loads(x) for x in log.path().read_text().splitlines()]


def test_the_log_is_private_one_json_line_and_cuts_long_text() -> None:
    log.record("tool_error", tool="browser_click", error="x" * 5000, views=[{"tabId": 1}])
    (line,) = lines()
    assert line["event"] == "tool_error"
    assert len(line["error"]) == 400
    assert line["views"] == [{"tabId": 1}]
    assert stat.S_IMODE(log.path().stat().st_mode) == 0o600


def test_the_log_moves_to_a_second_file_at_one_megabyte(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(log, "LIMIT_BYTES", 200)
    for n in range(6):
        log.record("e", n=n, pad="p" * 60)
    old = log.path().with_name("browser.log.1")
    assert old.exists()
    assert lines()[-1]["n"] == 5


def test_the_log_never_raises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "file").write_text("")
    monkeypatch.setattr(log, "path", lambda: tmp_path / "file" / "inside" / "browser.log")
    log.record("anything")


class Attempts:
    def __init__(self, busy_times: int, failure: str = BUSY) -> None:
        self.left, self.failure, self.calls = busy_times, failure, 0

    async def __call__(self) -> str:
        self.calls += 1
        if self.left > 0:
            self.left -= 1
            raise chrome_relay.ExtensionError(self.failure)
        return "connected"


def test_a_busy_browser_is_waited_for() -> None:
    session = server.Session(own="chrome", wait_seconds=5, poll_seconds=0.01)
    connect = Attempts(3)
    assert asyncio.run(session._until_free(connect)) == "connected"
    assert connect.calls == 4
    assert [x["event"] for x in lines()] == ["waiting"]


def test_the_wait_ends_with_who_holds_the_browser() -> None:
    session = server.Session(own="chrome", wait_seconds=0.05, poll_seconds=0.01)
    with pytest.raises(chrome_relay.ExtensionError) as err:
        asyncio.run(session._until_free(Attempts(10**6)))
    assert "in use by crm (process 7). Waited" in str(err.value)
    assert "browser_close" in str(err.value)
    assert [x["event"] for x in lines()] == ["waiting", "gave_up"]


def test_another_refusal_is_not_waited_for() -> None:
    session = server.Session(own="chrome", wait_seconds=5, poll_seconds=0.01)
    connect = Attempts(10, failure=chrome_relay.NOT_CONNECTED)
    with pytest.raises(chrome_relay.ExtensionError, match="not connected"):
        asyncio.run(session._until_free(connect))
    assert connect.calls == 1


def test_the_wait_is_not_cut_by_the_tool_deadline() -> None:
    async def go() -> str:
        session = server.Session(own="chrome", tool_seconds=0.05, wait_seconds=5, poll_seconds=0.02)
        return await server.within(session, "browser_navigate", session._until_free(Attempts(10)))

    assert asyncio.run(go()) == "connected"


class Held(server.Session):
    """A session that holds a fake browser."""

    closed = 0

    async def close(self) -> None:
        self.closed += 1
        self._context = None


def test_an_idle_browser_is_let_go_once_and_the_next_call_is_told() -> None:
    async def go() -> None:
        session = Held(own="chrome", idle_seconds=0.1)
        session._context = object()  # type: ignore[assignment]
        session._last_use = asyncio.get_running_loop().time()
        session._watch_idle()
        await asyncio.sleep(0.5)
        assert (session.closed, session._context) == (1, None)
        assert "let go after" in session.take_release_note()
        assert session.take_release_note() == ""

    asyncio.run(go())
    assert [x["event"] for x in lines()] == ["released_idle"]


def test_a_browser_in_use_is_kept() -> None:
    async def go() -> None:
        session = Held(own="chrome", idle_seconds=0.3)
        session._context = object()  # type: ignore[assignment]
        session._watch_idle()
        for _ in range(8):
            session._last_use = asyncio.get_running_loop().time()
            await asyncio.sleep(0.1)
        assert session.closed == 0
        assert session._idle_task is not None
        session._idle_task.cancel()

    asyncio.run(go())


def test_idle_seconds_zero_never_lets_go() -> None:
    async def go() -> None:
        session = Held(own="chrome", idle_seconds=0)
        session._watch_idle()
        assert session._idle_task is None

    asyncio.run(go())


def test_settings_come_from_the_machine_wide_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "config.toml"
    monkeypatch.setattr(config, "_global_path", lambda: path)
    assert config.browser_number("wait_seconds", 90.0) == 90.0
    path.write_text("[browser]\nwait_seconds = 30\nidle_release_seconds = -1\n")
    assert config.browser_number("wait_seconds", 90.0) == 30.0
    assert config.browser_number("idle_release_seconds", 300.0) == 300.0
    path.write_text('[browser]\nwait_seconds = "soon"\n')
    assert config.browser_number("wait_seconds", 90.0) == 90.0


MINIMIZED = [{"url": "https://a.test/", "active": True, "windowState": "minimized"}]
BEHIND = [{"url": "https://a.test/", "active": False, "windowState": "normal"}]
SHOWN = [{"url": "https://a.test/", "active": True, "windowState": "normal"}]


def test_the_hint_says_why_chrome_does_not_draw_the_tab() -> None:
    hint = server.drawing_hint
    assert "minimized" in hint(MINIMIZED, "https://a.test/", "browser_click")
    assert "behind another tab" in hint(BEHIND, "https://a.test/", "browser_take_screenshot")
    assert "covered" in hint(SHOWN, "https://a.test/", "browser_click")
    assert "Ask the human" in hint(SHOWN, "https://a.test/", "browser_click")


def test_the_hint_looks_at_the_tab_of_the_page_first() -> None:
    views = [*SHOWN, {"url": "https://b.test/", "active": True, "windowState": "minimized"}]
    assert "minimized" not in server.drawing_hint(views, "https://a.test/", "browser_click")
    assert "minimized" in server.drawing_hint(views, "https://b.test/", "browser_click")


def test_no_hint_for_a_tool_that_needs_no_drawing_or_when_nothing_is_known() -> None:
    assert server.drawing_hint(SHOWN, "https://a.test/", "browser_navigate") == ""
    assert server.drawing_hint(BEHIND, "https://a.test/", "browser_snapshot") != ""  # evidence


class Failing(server.Session):
    views: list[dict[str, Any]]
    error: Exception

    async def page(self) -> Any:
        raise self.error

    async def window_views(self) -> list[dict[str, Any]]:
        return self.views


def tool_error(session: Failing, name: str) -> str:
    mcp: McpServer = server.build(session)
    with pytest.raises(ToolError) as err:
        asyncio.run(mcp.call_tool(name, {"target": "e1"} if name == "browser_click" else {}))
    return str(err.value)


def test_a_click_that_timed_out_gets_the_hint_and_a_log_line() -> None:
    session = Failing(own="chrome")
    session.views, session.error = MINIMIZED, PlaywrightTimeout("Locator.click: Timeout 30000ms")
    text = tool_error(session, "browser_click")
    assert text.startswith("Error executing tool browser_click: Locator.click: Timeout 30000ms")
    assert "minimized" in text
    (line,) = lines()
    assert (line["event"], line["tool"], line["views"]) == (
        "tool_error",
        "browser_click",
        MINIMIZED,
    )
    assert "Timeout" in line["error"]


def test_an_error_that_is_not_a_timeout_is_logged_and_unchanged() -> None:
    session = Failing(own="chrome")
    session.views, session.error = MINIMIZED, RuntimeError("boom")
    text = tool_error(session, "browser_click")
    assert text == "Error executing tool browser_click: boom"
    assert lines()[0]["views"] == []


def test_the_log_holds_no_login_secret() -> None:
    session = Failing(own="chrome")
    session.concealed.add("hunter2-secret")
    session.views, session.error = [], RuntimeError("bad value hunter2-secret")
    tool_error(session, "browser_click")
    assert "hunter2-secret" not in log.path().read_text()


def test_the_host_logs_who_connects_who_is_refused_and_who_leaves(tmp_path: Path) -> None:
    import io
    import socket

    host = chrome_host.Host(io.BytesIO())

    def hello(name: str) -> tuple[socket.socket, socket.socket]:
        ours, theirs = socket.socketpair()
        ours.sendall(json.dumps({"name": name}).encode() + b"\n")
        return ours, theirs

    first, first_peer = hello("crm (process 1)")
    second, second_peer = hello("timbre (process 2)")
    import threading

    threading.Thread(target=host.serve_client, args=(first_peer,), daemon=True).start()
    for _ in range(100):
        if host._client is not None:
            break
        threading.Event().wait(0.02)
    host.serve_client(second_peer)
    first.close()
    for _ in range(100):
        if host._client is None:
            break
        threading.Event().wait(0.02)
    events = [(x["event"], x.get("client")) for x in lines()]
    assert events[0] == ("client_connected", "crm (process 1)")
    assert ("refused", "timbre (process 2)") in events
    assert os.path.exists(log.path())
