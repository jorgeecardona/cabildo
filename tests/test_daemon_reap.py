"""Daemon start fails intents that a dead daemon left running."""

from __future__ import annotations

import socket
import time

import pytest

from cabildo import daemon, store
from tests.conftest import make_session


def test_daemon_start_fails_intents_of_a_dead_daemon(conn):
    conn.execute(
        "INSERT INTO intents(created_at, from_session, action, params, status, worker, started_at) "
        "VALUES(?, 'x', 'spawn', '{}', 'running', ?, ?)",
        (1.0, f"{socket.gethostname()}:999999999", 1.0),
    )
    conn.commit()
    assert daemon._reap_dead_workers(conn) == 1
    row = conn.execute("SELECT status FROM intents").fetchone()
    assert row["status"] == "failed"


@pytest.mark.parametrize("started_at", [1.0, time.time()], ids=["old", "just started"])
def test_the_requester_of_an_interrupted_intent_gets_an_urgent_dm(conn, started_at):
    # #65: the intent ended as failed and nobody was told.
    make_session(conn, "x", project_name="alpha")
    store.register_session(conn, daemon.DAEMON_SESSION)
    conn.execute(
        "INSERT INTO intents(created_at, from_session, action, params, status, worker, started_at) "
        "VALUES(?, 'x', 'spawn', '{}', 'running', ?, ?)",
        (started_at, f"{socket.gethostname()}:999999999", started_at),
    )
    conn.commit()

    assert daemon._reap_dead_workers(conn) == 1

    (dm,) = conn.execute("SELECT body, urgent FROM messages WHERE to_session='x'").fetchall()
    assert dm["urgent"] == 1
    assert "did not finish" in dm["body"] and "cabildo service reload" in dm["body"]


def _running(conn, worker: str) -> int:
    cur = conn.execute(
        "INSERT INTO intents(created_at, from_session, action, params, status, worker, started_at) "
        "VALUES(1.0, 'x', 'spawn', '{}', 'running', ?, 1.0)",
        (worker,),
    )
    conn.commit()
    return cur.lastrowid


def test_an_old_intent_of_a_live_daemon_is_left_running(conn):
    # a push can run longer than STALE_AFTER: its requester must not be told it stopped
    _running(conn, daemon._worker_name())

    assert daemon._fail_interrupted(conn, daemon.STALE_AFTER) == 0
    assert conn.execute("SELECT status FROM intents").fetchone()["status"] == "running"


def test_a_late_result_does_not_replace_the_reported_failure(conn):
    intent_id = _running(conn, "other-host:1")
    assert daemon._fail_interrupted(conn, daemon.STALE_AFTER) == 1

    assert store.finish_intent(conn, intent_id, status="done", result={"ok": True}) is False
    assert conn.execute("SELECT status FROM intents").fetchone()["status"] == "failed"


def test_a_dead_daemons_push_goes_back_in_the_queue(conn):
    conn.execute(
        "INSERT INTO intents(created_at, from_session, action, params, status, worker, "
        "started_at, attempts) VALUES(1.0, 'x', 'push', '{}', 'running', ?, 1.0, 1)",
        (f"{socket.gethostname()}:999999999",),
    )
    conn.commit()

    assert daemon._reap_dead_workers(conn) == 0

    assert conn.execute("SELECT status FROM intents").fetchone()["status"] == "pending"
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
