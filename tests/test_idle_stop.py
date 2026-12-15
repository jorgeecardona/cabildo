"""idle_stop.tick: stop sessions idle longer than stop_idle_hours that have no keeps."""

from __future__ import annotations

import signal
import time

import pytest

from cabildo import idle_stop, store
from tests.conftest import make_session

HOUR = 3600.0
# A session last seen 30 hours ago should be stopped when stop_idle_hours=24.
OLD = time.time() - 30 * HOUR
# A session last seen 1 hour ago should NOT be stopped.
RECENT = time.time() - 1 * HOUR


def _set_last_seen(conn, session_id: str, ts: float) -> None:
    conn.execute(
        "UPDATE sessions SET last_seen_at=? WHERE session_id=?",
        (ts, session_id),
    )
    conn.commit()


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("CABILDO_HOME", str(tmp_path))


@pytest.fixture(autouse=True)
def _stop_idle_hours(monkeypatch):
    """Default: 24 h. Individual tests override via monkeypatch."""
    monkeypatch.setattr("cabildo.idle_stop.config.stop_idle_hours", lambda **_: 24.0)


def _make_conn():
    conn = store.connect()
    conn.execute("BEGIN")
    return conn


def test_does_nothing_when_disabled(monkeypatch):
    monkeypatch.setattr("cabildo.idle_stop.config.stop_idle_hours", lambda **_: 0.0)
    killed: list[tuple[int, int]] = []
    idle_stop.tick(kill=lambda pid, sig: killed.append((pid, sig)))
    assert killed == []


def test_stops_a_stoppable_session():
    conn = _make_conn()
    make_session(conn, "sess-a", claude_pid=12345)
    _set_last_seen(conn, "sess-a", OLD)
    conn.close()

    killed: list[tuple[int, int]] = []
    idle_stop.tick(kill=lambda pid, sig: killed.append((pid, sig)))

    assert (12345, signal.SIGTERM) in killed


def test_skips_a_recent_session():
    conn = _make_conn()
    make_session(conn, "sess-b", claude_pid=22222)
    _set_last_seen(conn, "sess-b", RECENT)
    conn.close()

    killed: list[tuple[int, int]] = []
    idle_stop.tick(kill=lambda pid, sig: killed.append((pid, sig)))

    assert 22222 not in [pid for pid, _ in killed]


def test_skips_session_with_role():
    conn = _make_conn()
    make_session(conn, "sess-c", claude_pid=33333)
    _set_last_seen(conn, "sess-c", OLD)
    store.set_role(conn, "sess-c", "lead", "owns the branch")
    conn.commit()
    conn.close()

    killed: list[tuple[int, int]] = []
    idle_stop.tick(kill=lambda pid, sig: killed.append((pid, sig)))

    assert 33333 not in [pid for pid, _ in killed]


def test_skips_session_with_no_pid():
    conn = _make_conn()
    make_session(conn, "sess-d", claude_pid=0)
    _set_last_seen(conn, "sess-d", OLD)
    conn.close()

    killed: list[tuple[int, int]] = []
    idle_stop.tick(kill=lambda pid, sig: killed.append((pid, sig)))

    assert killed == []


def test_handles_process_lookup_error():
    """A missing process (already dead) does not raise."""
    conn = _make_conn()
    make_session(conn, "sess-e", claude_pid=99991)
    _set_last_seen(conn, "sess-e", OLD)
    conn.close()

    def _gone(pid, sig):
        raise ProcessLookupError("gone")

    idle_stop.tick(kill=_gone)  # must not raise


def test_stops_multiple_stoppable_sessions():
    conn = _make_conn()
    make_session(conn, "sess-f", claude_pid=55555)
    make_session(conn, "sess-g", claude_pid=66666)
    _set_last_seen(conn, "sess-f", OLD)
    _set_last_seen(conn, "sess-g", OLD)
    conn.close()

    killed: list[int] = []
    idle_stop.tick(kill=lambda pid, sig: killed.append(pid))

    assert 55555 in killed
    assert 66666 in killed
