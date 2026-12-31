"""ATTN-10: a session that has someone to ask does not ask the person."""

from __future__ import annotations

import re

import pytest

from cabildo import config, guard, install, store
from tests.conftest import make_session


@pytest.fixture(autouse=True)
def _no_creator(monkeypatch):
    monkeypatch.delenv("CABILDO_PARENT", raising=False)


def _ask(conn):
    return guard.deny_reason(conn, "A", "AskUserQuestion", {})


def _role(monkeypatch, *asks: str) -> None:
    spec = config.Role("backend", asks=tuple(config.Ask(a, "scope") for a in asks))
    monkeypatch.setattr(config, "resolve_role", lambda *_a, **_k: spec)


def test_a_session_with_a_creator_is_told_to_send_to_it(conn, monkeypatch):
    monkeypatch.setenv("CABILDO_PARENT", "lead")

    assert 'to="lead"' in (_ask(conn) or "")


def test_a_session_with_no_creator_and_no_role_may_ask(conn):
    make_session(conn, "A")

    assert _ask(conn) is None


def test_a_role_that_names_a_role_to_ask_is_told_to_use_it(conn, monkeypatch):
    make_session(conn, "A")
    store.set_role(conn, "A", "backend")
    _role(monkeypatch, "product")

    assert "send_to_role" in (_ask(conn) or "")


def test_a_role_that_also_asks_the_person_may_ask(conn, monkeypatch):
    make_session(conn, "A")
    store.set_role(conn, "A", "backend")
    _role(monkeypatch, "product", "person")

    assert _ask(conn) is None


def test_the_hook_sees_the_question_tool():
    assert re.match(install.PRE_TOOL_MATCHER, "AskUserQuestion")
