"""Model check of the seats of a role (LIFE-1).

The properties: at most ``max`` conversations hold a role, and an ended session holds none.
The last tests run ``role_seats`` on the stored rows.
"""

from __future__ import annotations

import pytest

pytest.importorskip("musil")  # Python >=3.12
from musil import check

from cabildo import config, lifetime_store, role_seats, store
from tests.conftest import make_session


@pytest.mark.parametrize("limit", [0, 1, 2])
def test_every_reachable_seat_holds_the_invariants(limit: int) -> None:
    result = check(role_seats.model(limit))
    assert result.ok, result


@pytest.fixture
def _singleton(monkeypatch):
    specs = {"pm": config.Role("pm", "Needs.", max=1)}
    monkeypatch.setattr(config, "role_specs", lambda *a, **k: dict(specs))
    monkeypatch.setattr(lifetime_store, "_claude", lambda pid: pid > 0)


def _session(conn, name: str, pid: int) -> None:
    make_session(conn, name)
    lifetime_store.seen(conn, name, pid)


def _holders(conn) -> list[str]:
    row = store.get_session(conn, "one")
    assert row is not None
    project = row["project_name"]
    return [r["session_id"] for r in store.role_holders(conn, "pm", project)]


@pytest.mark.usefixtures("_singleton")
def test_a_holder_quiet_for_a_day_still_fills_the_role(conn) -> None:
    _session(conn, "one", 11)
    assert store.take_role(conn, "one", "pm") is None
    conn.execute("UPDATE sessions SET last_seen_at=last_seen_at-86400")
    conn.commit()
    _session(conn, "two", 12)

    assert "full (1)" in (store.take_role(conn, "two", "pm") or "")


@pytest.mark.usefixtures("_singleton")
def test_an_ended_session_holds_no_role_and_takes_none(conn) -> None:
    _session(conn, "one", 11)
    assert store.take_role(conn, "one", "pm") is None
    lifetime_store.exited(conn, "one", 11)

    assert _holders(conn) == []
    assert "has ended" in (store.take_role(conn, "one", "pm") or "")


@pytest.mark.usefixtures("_singleton")
def test_a_resumed_session_loses_a_role_that_filled(conn) -> None:
    _session(conn, "one", 11)
    assert store.take_role(conn, "one", "pm") is None
    lifetime_store.exited(conn, "one", 11)
    _session(conn, "two", 12)
    assert store.take_role(conn, "two", "pm") is None

    conn.execute(
        "INSERT INTO life_sessions (conversation, state, pid, started_at) "
        "VALUES ('one','idle',11,0)"
    )
    conn.commit()
    lifetime_store.seen(conn, "one", 11)

    assert _holders(conn) == ["two"]
    row = store.get_session(conn, "one")
    assert row is not None
    assert not row["role"]
