"""How a session ends when it does not end on purpose (LIFE-3)."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator

import pytest

pytest.importorskip("musil")
from cabildo import lifetime_store, store


@pytest.fixture
def conn(home) -> Iterator:
    conn = store.connect()
    yield conn
    conn.close()


@pytest.fixture
def process() -> Iterator[subprocess.Popen]:
    child = subprocess.Popen(["sleep", "60"])
    yield child
    child.kill()
    child.wait()


def _state(conn, conversation: str) -> str:
    return lifetime_store.ConversationStore(conn, conversation).load().state


def _working(conn, conversation: str, pid: int) -> None:
    lifetime_store.seen(conn, conversation, pid)
    lifetime_store.turn(conn, conversation, "prompt")


def _die(child: subprocess.Popen) -> None:
    child.kill()
    child.wait()


@pytest.mark.parametrize(("clean", "state"), [(True, "ended"), (False, "crashed")])
def test_an_exit_without_session_end_is_a_crash(conn, process, clean, state) -> None:
    _working(conn, "c1", process.pid)
    _die(process)

    lifetime_store.exited(conn, "c1", process.pid, clean=clean)

    assert _state(conn, "c1") == state


def test_a_conversation_ended_on_purpose_does_not_crash(conn, process) -> None:
    _working(conn, "c1", process.pid)
    lifetime_store.stop_resuming(conn, "c1")
    _die(process)

    lifetime_store.exited(conn, "c1", process.pid)

    assert _state(conn, "c1") == "ended"


def test_an_exit_before_any_hook_is_a_failed_start(conn) -> None:
    lifetime_store.apply(conn, "c1", "start")

    lifetime_store.exited(conn, "c1", 0)

    assert _state(conn, "c1") == "start_failed"


def test_reconcile_leaves_a_session_whose_process_runs(conn, process) -> None:
    _working(conn, "c1", process.pid)

    assert lifetime_store.reconcile(conn, lost=True) == []
    assert _state(conn, "c1") == "working"


def test_reconcile_leaves_a_start_that_has_no_process_yet(conn) -> None:
    lifetime_store.apply(conn, "c1", "start")

    assert lifetime_store.reconcile(conn, lost=False) == []
