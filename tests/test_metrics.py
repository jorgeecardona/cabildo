"""Hook telemetry in its own file: retention, the move out of the bus database, the hourly pass."""

from __future__ import annotations

import sqlite3

import pytest

from cabildo import metrics, store
from cabildo.hooks import cli as hook_cli

DAY = 86400.0
NOW = 1_800_000_000.0


@pytest.fixture
def meter(home):
    c = metrics.connect()
    yield c
    c.close()


def _fire(meter, at, event="stop", ms=1.0, sid="s"):
    metrics.record(meter, session_id=sid, event=event, injected_chars=0, elapsed_ms=ms, at=at)


def _old_table(bus: sqlite3.Connection, rows: list[tuple[float, str]]) -> None:
    """The ``hook_metrics`` table an older cabildo kept in the bus database."""
    bus.execute(
        "CREATE TABLE IF NOT EXISTS hook_metrics (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "at REAL NOT NULL, session_id TEXT, event TEXT NOT NULL, "
        "injected_chars INTEGER NOT NULL DEFAULT 0, elapsed_ms REAL)"
    )
    bus.executemany(
        "INSERT INTO hook_metrics(at, session_id, event, injected_chars, elapsed_ms) "
        "VALUES (?, 's', ?, 0, 1.0)",
        rows,
    )
    bus.commit()


def test_the_metrics_file_is_not_the_bus_file(home, conn):
    metrics.connect().close()
    assert metrics.db_path() != store.db_path()
    assert metrics.db_path().exists()
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "hook_metrics" not in tables


def test_prune_keeps_the_last_30_days(meter):
    _fire(meter, NOW - 31 * DAY)
    _fire(meter, NOW - 29 * DAY)
    assert metrics.prune(meter, NOW) == 1
    assert metrics.summary(meter)["total"]["fires"] == 1


def test_prune_truncates_the_write_ahead_log(meter):
    for i in range(300):
        _fire(meter, NOW - 40 * DAY + i)
    metrics.prune(meter, NOW)
    wal = metrics.db_path().with_name("metrics.db-wal")
    assert not wal.exists() or wal.stat().st_size == 0


def test_adopt_moves_the_last_30_days_and_drops_the_old_table(meter, conn):
    _old_table(conn, [(NOW - 40 * DAY, "old"), (NOW - 2 * DAY, "recent"), (NOW - DAY, "recent")])
    assert metrics.adopt(conn, meter, NOW) == 2
    assert {e["event"] for e in metrics.summary(meter)["per_event"]} == {"recent"}
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        conn.execute("SELECT 1 FROM hook_metrics")


def test_adopt_leaves_an_empty_old_table_alone(meter, conn):
    _old_table(conn, [])
    assert metrics.adopt(conn, meter, NOW) == 0


def test_tick_adopts_then_prunes(home, conn):
    _old_table(conn, [(NOW - 40 * DAY, "old"), (NOW - DAY, "recent")])
    metrics.tick(NOW)
    metrics.tick(NOW)  # a second pass finds nothing to move
    meter = metrics.connect()
    try:
        assert metrics.summary(meter)["total"]["fires"] == 1
    finally:
        meter.close()


def test_the_95th_percentile_of_a_hook_is_in_the_summary(meter):
    for ms in range(1, 101):
        _fire(meter, NOW, ms=float(ms))
    (stop,) = metrics.summary(meter)["per_event"]
    assert stop["p95_ms"] == 95.0


def test_count_counts_one_event_since_a_time(meter):
    _fire(meter, NOW - 2 * DAY, event="push_wake")
    _fire(meter, NOW, event="push_wake")
    _fire(meter, NOW, event="stop")
    assert metrics.count(meter, "push_wake", NOW - DAY) == 1


def test_a_hook_writes_its_row_to_the_metrics_file(home, conn):
    hook_cli._record("stop", "{}", "", 3.0)
    meter = metrics.connect()
    try:
        assert metrics.summary(meter)["total"]["fires"] == 1
    finally:
        meter.close()
