"""ROLES-14: a session started with a role holds it, and its starter hears when it does not."""

from __future__ import annotations

from pathlib import Path

import pytest

from cabildo import config, store
from cabildo import mcp_server as srv
from cabildo.hooks import session_start
from tests.conftest import make_session


def start_with_role(monkeypatch: pytest.MonkeyPatch, tmp: Path, **role: object) -> str:
    """Run the SessionStart hook of a session that ``lead`` started with the role ``dev``."""
    seen: dict[str, str] = {}
    spec = config.Role("dev", **role)  # type: ignore[arg-type]
    monkeypatch.setattr(config, "resolve_role", lambda *_a, **_k: spec)
    data = {"session_id": "b", "cwd": str(tmp), "source": "startup"}
    monkeypatch.setattr(session_start, "read_input", lambda: data)
    monkeypatch.setattr(
        session_start, "emit_context", lambda _e, text, **_k: seen.update(text=text)
    )
    monkeypatch.setattr("cabildo.context.resolve_claude_pid", lambda *_a, **_k: 4242)
    monkeypatch.setattr("cabildo.context.git_project", lambda *_a, **_k: ("/r/alpha", "alpha"))
    monkeypatch.setenv("CABILDO_ROLE", "dev")
    monkeypatch.setenv("CABILDO_PARENT", "lead")
    session_start.main()
    return seen["text"]


def to_lead() -> list[str]:
    with store.connect() as conn:
        rows = conn.execute("SELECT body FROM messages WHERE to_session='lead'")
        return [r["body"] for r in rows]


def test_a_started_session_holds_its_role_before_its_first_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    text = start_with_role(monkeypatch, tmp_path)
    with store.connect() as conn:
        assert store.get_session(conn, "b")["role"] == "dev"  # type: ignore[index]
    assert "cabildo gave you the role dev. Do not call set_role" in text
    assert to_lead() == []


def test_the_starter_hears_when_the_role_is_refused_at_the_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with store.connect() as conn:
        make_session(conn, "other", project_name="alpha")
        store.set_role(conn, "other", "dev", None)
    start_with_role(monkeypatch, tmp_path, max=1)
    (body,) = to_lead()
    assert "does not have the role dev" in body and "is full (1)" in body


def test_set_role_for_a_role_already_held_is_not_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """A role that acts on other sessions is given from outside; asking again must not fail."""
    with store.connect() as conn:
        make_session(conn, "A", claude_pid=111)
        store.set_role(conn, "A", "lead", "keeps order")
    monkeypatch.setattr(srv, "resolve_claude_pid", lambda: 111)
    monkeypatch.setattr(config, "authority_refusal", lambda *_a: "an agent cannot take it")
    assert srv.set_role("lead") == {
        "ok": True,
        "role": "lead",
        "already_held": True,
        "session_id": "A",
    }
    assert srv.set_role("other")["ok"] is False
