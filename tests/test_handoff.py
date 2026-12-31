"""handoff: a session that replaces another after /clear takes its role and its context."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from cabildo import config, handoff, store
from cabildo.hooks import session_start
from tests.conftest import make_session

NOW = time.time()


def row(conn: Any, session_id: str) -> Any:
    found = store.get_session(conn, session_id)
    assert found is not None
    return found


def old_session(conn: Any, pid: int = 4242) -> None:
    make_session(conn, "old", project="/r/alpha", project_name="alpha", claude_pid=pid)
    store.set_role(conn, "old", "pm", "owns needs")
    conn.execute(
        "INSERT INTO transcript_messages(session_id, uuid, ts, role, project_name, body) "
        "VALUES('old','u1',?,'user','alpha','plan the december release of the registry')",
        (NOW - 600,),
    )
    conn.execute(
        "INSERT INTO transcript_messages(session_id, uuid, ts, role, project_name, body) "
        "VALUES('old','u2',?,'assistant','alpha','Drafted the plan. Next: ask backend about export.')",
        (NOW - 300,),
    )
    conn.commit()


def test_the_process_links_a_cleared_session_to_the_one_it_replaced() -> None:
    conn = store.connect()
    old_session(conn)
    make_session(conn, "new", project="/r/alpha", project_name="alpha", claude_pid=4242)
    got = store.replaced_session(conn, "new", 4242)
    assert got is not None
    assert got["session_id"] == "old"


def test_an_unknown_process_or_an_old_session_links_nothing() -> None:
    conn = store.connect()
    old_session(conn)
    assert store.replaced_session(conn, "new", 0) is None
    assert store.replaced_session(conn, "new", 4242, now=time.time() + 3600) is None
    assert store.replaced_session(conn, "new", 9999) is None


def test_the_handoff_names_the_role_the_goal_and_the_last_message() -> None:
    conn = store.connect()
    old_session(conn)
    text = handoff.text(conn, row(conn, "old"), NOW)
    assert "role pm" in text
    assert "plan the december release" in text
    assert "ask backend about export" in text


def test_a_session_with_no_record_says_so() -> None:
    conn = store.connect()
    make_session(conn, "old", project_name="alpha")
    store.set_role(conn, "old", "pm", None)
    assert "Nothing was recorded" in handoff.text(conn, row(conn, "old"), NOW)


def test_the_handoff_starts_with_the_goal_of_the_role(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        config, "role_specs", lambda *_a, **_k: {"pm": config.Role("pm", goal="Keep needs sorted.")}
    )
    conn = store.connect()
    make_session(conn, "old", project_name="alpha")
    store.set_role(conn, "old", "pm", None)
    text = handoff.text(conn, row(conn, "old"), NOW)
    assert "The goal of this role: Keep needs sorted." in text
    assert "Nothing was recorded" not in text


def run_start(monkeypatch: pytest.MonkeyPatch, source: str, pid: int, tmp: Path) -> dict[str, str]:
    seen: dict[str, str] = {}
    monkeypatch.setattr(
        session_start,
        "read_input",
        lambda: {"session_id": "new", "cwd": str(tmp), "source": source},
    )
    monkeypatch.setattr(
        session_start, "emit_context", lambda _e, text, **_k: seen.update(text=text)
    )
    monkeypatch.setattr("cabildo.context.resolve_claude_pid", lambda *_a, **_k: pid)
    monkeypatch.setattr("cabildo.context.git_project", lambda *_a, **_k: ("/r/alpha", "alpha"))
    monkeypatch.delenv("CABILDO_ROLE", raising=False)
    session_start.main()
    return seen


def test_clear_in_the_same_process_gives_the_new_session_the_role_and_the_handoff(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    conn = store.connect()
    old_session(conn)
    seen = run_start(monkeypatch, "clear", 4242, tmp_path)
    assert row(conn, "new")["role"] == "pm"
    assert "plan the december release" in seen["text"]


def test_a_plain_start_in_the_same_process_does_not_take_the_role(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    conn = store.connect()
    old_session(conn)
    run_start(monkeypatch, "startup", 4242, tmp_path)
    assert not row(conn, "new")["role"]
