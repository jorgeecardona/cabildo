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
        "VALUES(?, 'x', 'push', '{}', 'running', ?, ?)",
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
        "VALUES(?, 'x', 'push', '{}', 'running', ?, ?)",
        (started_at, f"{socket.gethostname()}:999999999", started_at),
    )
    conn.commit()

    assert daemon._reap_dead_workers(conn) == 1

    (dm,) = conn.execute("SELECT body, urgent FROM messages WHERE to_session='x'").fetchall()
    assert dm["urgent"] == 1
    assert "did not finish" in dm["body"] and "cabildo service reload" in dm["body"]
