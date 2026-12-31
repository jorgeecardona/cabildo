"""When the daemon may wake a conversation, and the code that runs the model (LIFE-1)."""

from __future__ import annotations

import pytest

pytest.importorskip("musil")  # Python >=3.12
from musil import check

from cabildo import actions, lifetime_store, store, wake_model
from tests.conftest import make_session


@pytest.mark.parametrize("limit", [0, 1, 3])
def test_the_wake_model_holds(limit: int) -> None:
    result = check(wake_model.model(limit))
    assert result.ok, result


@pytest.fixture
def _wakeable(conn, monkeypatch, tmp_path) -> list[str]:
    started: list[str] = []
    monkeypatch.setattr("cabildo.roles_keep.workspace_open", lambda: True)
    monkeypatch.setattr("os.getloadavg", lambda: (0.0, 0.0, 0.0))
    monkeypatch.setattr("cabildo.procs.resumes", lambda _sid: False)
    monkeypatch.setattr("cabildo.config.wake_max_per_hour", lambda: 1)
    monkeypatch.setattr(
        "cabildo.in_use.start_resumed", lambda sid, *_a, **_k: started.append(sid) or ""
    )
    make_session(conn, "one", project=str(tmp_path), project_name="x")
    return started


def _wake() -> dict:
    return actions.wake({"session_id": "one"}, actions.Ctx(worker="test"))


def _request(conn) -> int:
    return store.request_wake(conn, "two", None, None, "one", 1)


def test_a_limit_of_one_wakes_once(conn, _wakeable) -> None:
    first = _request(conn)  # its own row is not counted while it runs
    conn.execute("UPDATE intents SET status='running' WHERE id=?", (first,))
    conn.commit()

    assert _wake()["ok"]
    conn.execute("UPDATE intents SET status='done' WHERE id=?", (first,))
    conn.commit()
    with pytest.raises(actions.Reject, match="rate limit"):
        _wake()
    assert _wakeable == ["one"]


def test_a_conversation_ended_on_purpose_is_not_woken(conn, _wakeable) -> None:
    lifetime_store.stop_resuming(conn, "one")

    with pytest.raises(actions.Reject, match="was ended"):
        _wake()
    assert _wakeable == []
