"""A tag that names a ``[roles]`` entry makes the session hold that role."""

from __future__ import annotations

from typing import Literal

import pytest

from cabildo import config, notify, questions, store
from tests.conftest import make_session

ROSTER = {"pm": "Owns needs and priorities.", "backend": "Owns src/."}


@pytest.fixture(autouse=True)
def _roster(monkeypatch):
    monkeypatch.setattr(
        config, "role_specs", lambda *a, **k: {n: config.Role(n, t) for n, t in ROSTER.items()}
    )


def _tag(conn, sid, tag, op: Literal["add", "remove"] = "add"):
    store.log_tag_change(conn, f"key-{sid}", [sid], tag, op)


def _ask(conn, sid, role="pm", body="what is the priority?"):
    store.post_message(
        conn, from_session=sid, from_handle=None, body=body, to_role=role, project="alpha"
    )
    return conn.execute("SELECT guid FROM messages WHERE to_role IS NOT NULL").fetchone()["guid"]


def _bodies(conn, sid):
    return [m["body"] for m in store.inbox(conn, sid)]


def test_a_tag_naming_a_roster_role_is_held(conn):
    make_session(conn, "a")
    _tag(conn, "a", "PM")
    assert store.held_roles(conn, "a") == {"pm"}
    assert store.tag_roles(conn, "a") == {"pm": ROSTER["pm"]}


def test_a_tag_outside_the_roster_is_not_a_role(conn):
    make_session(conn, "a")
    _tag(conn, "a", "wip")
    assert store.held_roles(conn, "a") == frozenset()


def test_a_removed_tag_drops_the_role(conn):
    make_session(conn, "a")
    _tag(conn, "a", "pm")
    _tag(conn, "a", "pm", "remove")
    assert store.held_roles(conn, "a") == frozenset()


def test_one_session_holds_several_roles_and_set_role_still_counts(conn):
    make_session(conn, "a")
    store.set_role(conn, "a", "Reviewer", None)
    _tag(conn, "a", "pm")
    _tag(conn, "a", "backend")
    assert store.held_roles(conn, "a") == {"reviewer", "pm", "backend"}


def test_a_tag_role_receives_a_role_question(conn):
    make_session(conn, "asker")
    make_session(conn, "pm")
    make_session(conn, "dev")
    _tag(conn, "pm", "pm")
    _ask(conn, "asker")
    assert _bodies(conn, "pm") == ["what is the priority?"]
    assert _bodies(conn, "dev") == []


def test_a_question_waits_until_a_session_is_tagged(conn):
    make_session(conn, "asker")
    make_session(conn, "late")
    _ask(conn, "asker")
    assert _bodies(conn, "late") == []
    _tag(conn, "late", "pm")
    assert _bodies(conn, "late") == ["what is the priority?"]


def test_an_answer_from_a_tag_holder_closes_it_for_the_others(conn):
    make_session(conn, "asker")
    make_session(conn, "pm1")
    make_session(conn, "pm2")
    _tag(conn, "pm1", "pm")
    store.set_role(conn, "pm2", "pm", None)
    guid = _ask(conn, "asker")
    store.post_message(
        conn,
        from_session="pm1",
        from_handle=None,
        body="ship A",
        to_session="asker",
        reply_to=guid,
        project="alpha",
    )
    assert _bodies(conn, "pm2") == []
    assert questions.open_for_role(conn, "pm", "alpha") == []


def test_agents_with_role_finds_tag_holders(conn):
    make_session(conn, "a")
    make_session(conn, "b")
    _tag(conn, "a", "backend")
    assert [r["session_id"] for r in store.agents_with_role(conn, "Backend")] == ["a"]


def test_a_tag_follows_the_conversation_to_a_new_session_id(conn):
    make_session(conn, "new")
    store.log_tag_change(conn, "conv", ["old", "new"], "pm", "add")
    assert store.held_roles(conn, "new") == {"pm"}


def test_the_banner_names_a_tag_role_with_its_text(conn):
    make_session(conn, "a")
    _tag(conn, "a", "pm")
    banner = notify.session_banner(conn, "a")
    assert "Your role (by tag): pm" in banner
    assert ROSTER["pm"] in banner
