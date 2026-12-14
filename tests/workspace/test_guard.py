"""``_guard``: an error in a timer callback is logged once and does not end the workspace."""

from __future__ import annotations

import asyncio

from cabildo import store
from cabildo.workspace import app


def _log(state_home) -> str:
    path = state_home / app.APP / "switcher.err"
    return path.read_text() if path.exists() else ""


def test_a_failing_tick_is_swallowed_and_logged_once(state_home, monkeypatch):
    monkeypatch.setattr(app, "_LOGGED", set())
    calls: list[int] = []

    def tick() -> None:
        calls.append(1)
        msg = "the bus database needs a newer cabildo"
        raise store.SchemaTooNew(msg)

    guarded = app._guard(tick)
    assert guarded() is None and guarded() is None  # neither raises
    assert len(calls) == 2  # it ran both times
    assert _log(state_home).count("Traceback") == 1  # one trace, not one per tick


def test_a_failing_async_tick_is_swallowed_too(state_home, monkeypatch):
    monkeypatch.setattr(app, "_LOGGED", set())

    async def tick() -> None:
        msg = "boom"
        raise RuntimeError(msg)

    assert asyncio.run(app._guard(tick)()) is None
    assert "boom" in _log(state_home)


def test_a_tick_that_works_returns_its_value():
    assert app._guard(lambda: 3)() == 3
