"""``roles_poke``: a digest wakes a quiet holder of a role, and nothing is sent when it is empty."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from cabildo import cloud, config, health, roles_poke, store
from tests.conftest import make_session

NOW = time.time()
HOUR = 3600.0


@pytest.fixture(autouse=True)
def _calm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(roles_poke, "protected", lambda _now: False)
    monkeypatch.setattr(roles_poke, "throttling", lambda _conn: False)
    monkeypatch.setattr(roles_poke, "alive", lambda _row: True)


def _holder(conn, sid: str = "pm1", *, quiet_hours: float = 8, model: str = "") -> None:
    make_session(conn, sid)
    store.take_role(conn, sid, "pm")
    conn.execute(
        "UPDATE sessions SET last_seen_at=?, model=? WHERE session_id=?",
        (NOW - quiet_hours * HOUR, model or None, sid),
    )
    conn.commit()


def _dm(conn, to: str, body: str = "hello", *, hours_ago: float = 1, sender: str = "other") -> int:
    return store.post_message(
        conn,
        from_session=sender,
        from_handle=None,
        body=body,
        to_session=to,
        created_at=NOW - hours_ago * HOUR,
    )


def _pokes(conn, sid: str) -> list[str]:
    return [
        r["body"]
        for r in conn.execute(
            "SELECT body FROM messages WHERE from_session='daemon' AND to_session=? "
            "AND body LIKE ?",
            (sid, roles_poke.POKE_MARK + "%"),
        )
    ]


def _supervisor(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, poke: float = 6 * HOUR):
    spec = config.Role("pm", poke=poke)
    monkeypatch.setattr(config, "role_specs", lambda *_a, **_k: {"pm": spec})
    (tmp_path / ".git").mkdir(exist_ok=True)
    monkeypatch.setattr(cloud, "project_registry", lambda: {"alpha": {"roots": [str(tmp_path)]}})
    monkeypatch.setattr(roles_poke.metrics, "event", lambda *_a, **_k: None)
    return roles_poke.Supervisor(lambda _msg: None, load=lambda: 0.1, cores=4)


# --- the digest ---------------------------------------------------------------------------------


def test_nothing_waiting_gives_an_empty_digest(conn) -> None:
    _holder(conn)
    found = roles_poke.digest(conn, "pm1", "pm", "alpha", NOW)
    assert found.empty


def test_an_unread_message_older_than_five_minutes_counts(conn) -> None:
    _holder(conn)
    _dm(conn, "pm1", hours_ago=1)
    _dm(conn, "pm1", hours_ago=0.01)  # 36 seconds: still on its way to a turn
    found = roles_poke.digest(conn, "pm1", "pm", "alpha", NOW)
    assert found.unread == 1 and not found.empty
    assert "1 unread message(s)" in found.text


def test_an_earlier_poke_is_not_counted_as_unread(conn) -> None:
    _holder(conn)
    _dm(conn, "pm1", roles_poke.POKE_MARK + ": pm", hours_ago=9, sender="daemon")
    assert roles_poke.digest(conn, "pm1", "pm", "alpha", NOW).empty


def test_a_claim_held_for_hours_and_an_old_pending_intent_count(conn) -> None:
    _holder(conn)
    conn.execute(
        "INSERT INTO claims(resource, holder_session, acquired_at, expires_at) VALUES (?,?,?,?)",
        ("file:x", "pm1", NOW - 8 * HOUR, NOW + HOUR),
    )
    conn.execute(
        "INSERT INTO intents(created_at, from_session, action, params, status) VALUES (?,?,?,?,?)",
        (NOW - 2 * HOUR, "pm1", "push", "{}", "pending"),
    )
    conn.commit()
    found = roles_poke.digest(conn, "pm1", "pm", "alpha", NOW)
    assert (found.claims, found.intents) == (1, 1)


# --- the limits ---------------------------------------------------------------------------------


def test_the_interval_has_a_floor_and_opus_has_a_higher_one() -> None:
    assert roles_poke.interval_for(60.0, "claude-sonnet-5-5") == HOUR
    assert roles_poke.interval_for(6 * HOUR, "claude-sonnet-5-5") == 6 * HOUR
    assert roles_poke.interval_for(HOUR, "claude-opus-5-5") == 4 * HOUR


def test_a_quiet_holder_with_a_digest_is_poked_once(conn, monkeypatch, tmp_path) -> None:
    _holder(conn)
    _dm(conn, "pm1")
    sup = _supervisor(monkeypatch, tmp_path)
    assert sup._project(conn, "alpha", [str(tmp_path)], NOW) == 1
    assert len(_pokes(conn, "pm1")) == 1
    assert (
        sup._project(conn, "alpha", [str(tmp_path)], NOW + 60) == 0
    )  # not again within the interval


def test_an_empty_digest_sends_nothing(conn, monkeypatch, tmp_path) -> None:
    _holder(conn)
    sup = _supervisor(monkeypatch, tmp_path)
    assert sup._project(conn, "alpha", [str(tmp_path)], NOW) == 0
    assert _pokes(conn, "pm1") == []


def test_a_holder_seen_lately_is_not_poked(conn, monkeypatch, tmp_path) -> None:
    _holder(conn, quiet_hours=1)
    _dm(conn, "pm1", hours_ago=3)
    sup = _supervisor(monkeypatch, tmp_path)
    assert sup._project(conn, "alpha", [str(tmp_path)], NOW) == 0


def test_a_role_without_poke_is_never_poked(conn, monkeypatch, tmp_path) -> None:
    _holder(conn)
    _dm(conn, "pm1")
    sup = _supervisor(monkeypatch, tmp_path, poke=0.0)
    assert sup._project(conn, "alpha", [str(tmp_path)], NOW) == 0


def test_there_is_no_daily_cap(conn, monkeypatch, tmp_path) -> None:
    _holder(conn)
    _dm(conn, "pm1")
    sup = _supervisor(monkeypatch, tmp_path, poke=HOUR)
    for i in range(5):
        assert sup._project(conn, "alpha", [str(tmp_path)], NOW + i * 1.1 * HOUR) == 1
    assert len(_pokes(conn, "pm1")) == 5


def test_a_poke_is_dated_with_the_time_of_its_pass(conn, monkeypatch, tmp_path) -> None:
    _holder(conn)
    _dm(conn, "pm1")
    sup = _supervisor(monkeypatch, tmp_path)
    sup._project(conn, "alpha", [str(tmp_path)], NOW + 10 * HOUR)
    assert roles_poke.last_poke(conn, "pm1") == NOW + 10 * HOUR


def test_a_holder_whose_claude_does_not_run_is_not_poked(conn, monkeypatch, tmp_path) -> None:
    _holder(conn)
    _dm(conn, "pm1")
    monkeypatch.setattr(roles_poke, "alive", lambda _row: False)
    sup = _supervisor(monkeypatch, tmp_path)
    assert sup._project(conn, "alpha", [str(tmp_path)], NOW) == 0


def test_the_pass_does_nothing_when_loaded_hot_or_protected(conn, monkeypatch, tmp_path) -> None:
    _holder(conn)
    _dm(conn, "pm1")
    sup = _supervisor(monkeypatch, tmp_path)
    busy = roles_poke.Supervisor(lambda _m: None, load=lambda: 9.0, cores=4)
    assert busy.tick(NOW) == 0
    monkeypatch.setattr(roles_poke, "protected", lambda _now: True)
    assert sup.tick(NOW) == 0
    monkeypatch.setattr(roles_poke, "protected", lambda _now: False)
    monkeypatch.setattr(roles_poke, "throttling", lambda _conn: True)
    assert sup.tick(NOW) == 0
    assert _pokes(conn, "pm1") == []


def test_only_the_first_holder_gets_the_role_questions(conn, monkeypatch, tmp_path) -> None:
    _holder(conn, "pm1")
    _holder(conn, "pm2")
    conn.execute("UPDATE sessions SET last_seen_at=? WHERE session_id='pm1'", (NOW - 7 * HOUR,))
    conn.execute("UPDATE sessions SET last_seen_at=? WHERE session_id='pm2'", (NOW - 8 * HOUR,))
    conn.commit()
    store.post_message(
        conn,
        from_session="asker",
        from_handle=None,
        body="what is the price?",
        to_role="pm",
        project=store.role_key("alpha"),
        created_at=NOW - 3 * HOUR,
    )
    sup = _supervisor(monkeypatch, tmp_path)
    assert sup._project(conn, "alpha", [str(tmp_path)], NOW) == 1  # pm2 has nothing of its own
    assert len(_pokes(conn, "pm1")) == 1 and _pokes(conn, "pm2") == []


# --- the setting and the protected window -------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "seconds"),
    [("30m", 1800.0), ("6h", 6 * HOUR), ("1d", 86400.0), ("1.5h", 5400.0)],
)
def test_poke_reads_minutes_hours_and_days(value: str, seconds: float) -> None:
    assert config._duration(value) == seconds


@pytest.mark.parametrize("bad", ["", "h", "6", "0h", "-2h", "6x", 6, True, None, ["6h"]])
def test_poke_ignores_what_is_not_a_duration(bad: object) -> None:
    assert config._duration(bad) == 0.0


def test_a_protected_window_is_found_by_the_public_helper() -> None:
    import datetime as dt

    window = health.parse_window("weekends 14:00-24:00")
    assert window is not None
    windows = (window,)
    saturday = dt.datetime(2026, 12, 12, 15, 0, tzinfo=dt.UTC)
    assert health.in_protected_window(windows, saturday)
    assert not health.in_protected_window(windows, dt.datetime(2026, 12, 14, 15, 0, tzinfo=dt.UTC))


def test_a_project_with_no_registry_roots_is_poked_from_the_folder_of_its_sessions(
    conn, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    supervisor = _supervisor(monkeypatch, tmp_path)
    monkeypatch.setattr(cloud, "project_registry", lambda: {"alpha": {"roots": []}})
    _holder(conn)
    conn.execute("UPDATE sessions SET project=? WHERE session_id='pm1'", (str(tmp_path),))
    conn.commit()
    _dm(conn, "pm1", hours_ago=7)
    assert supervisor.tick(NOW) == 1


def test_the_log_says_once_an_hour_what_the_pass_saw(
    conn, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lines: list[str] = []
    supervisor = _supervisor(monkeypatch, tmp_path)
    supervisor._log = lines.append
    _holder(conn)
    for minute in range(3):
        supervisor.tick(NOW + minute * 60)
    assert lines == ["roles poke: 1 holder(s) of a role with poke: 1 with nothing waiting"]
    supervisor._load = lambda: 99.0
    supervisor.tick(NOW + HOUR + 1)
    assert lines[-1] == "roles poke: pass skipped: the load is over the number of cores"
