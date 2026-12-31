"""ATTN-11: the creator of a session hears when it stays stopped after Esc."""

from __future__ import annotations

import io
import json
import sys
import time

import pytest

from cabildo import host, lifetime_store, prompts
from cabildo.hooks import interrupt
from tests.conftest import make_session

LATER = prompts.REPORT_AFTER + 1


def _hosted(parent: str) -> list[host.Record]:
    return [host.Record("h1", "/r", ("claude",), 1000, 24, 80, 0.0, parent=parent)]


@pytest.fixture
def stopped(conn, home, monkeypatch):
    """A working session in which a person pressed Esc."""
    make_session(conn, "child", claude_pid=1000)
    lifetime_store.seen(conn, "child", 0)
    lifetime_store.turn(conn, "child", "prompt")
    data = {"session_id": "child", "cwd": str(home)}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(data)))
    interrupt.main()
    return conn


def _to_lead(conn) -> list[str]:
    rows = conn.execute("SELECT body FROM messages WHERE to_session='lead'")
    return [r["body"] for r in rows]


def test_the_creator_is_told_once_after_a_minute(stopped):
    now = time.time()
    assert prompts.report_interrupts(stopped, _hosted("lead"), now) == 0

    assert prompts.report_interrupts(stopped, _hosted("lead"), now + LATER) == 1
    assert prompts.report_interrupts(stopped, _hosted("lead"), now + 2 * LATER) == 0

    (body,) = _to_lead(stopped)
    assert 'sibling_send with id="h1"' in body


def test_a_new_prompt_cancels_the_report(stopped):
    lifetime_store.turn(stopped, "child", "prompt")
    lifetime_store.turn(stopped, "child", "rest")

    assert prompts.report_interrupts(stopped, _hosted("lead"), time.time() + LATER) == 0


def test_a_session_with_no_creator_is_not_reported(stopped):
    assert prompts.report_interrupts(stopped, _hosted(""), time.time() + LATER) == 0
    assert not _to_lead(stopped)


def test_each_interrupt_is_reported(stopped):
    now = time.time()
    prompts.report_interrupts(stopped, _hosted("lead"), now + LATER)
    lifetime_store.turn(stopped, "child", "prompt")
    lifetime_store.interrupted(stopped, "child")

    assert prompts.report_interrupts(stopped, _hosted("lead"), time.time() + LATER) == 1
