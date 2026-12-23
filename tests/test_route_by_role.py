"""``store.post_to_role_holders`` reads the holders and posts inside one write transaction."""

from __future__ import annotations

import sqlite3

import pytest

from cabildo import store

from .conftest import make_session


def test_no_role_changes_between_the_read_of_the_holders_and_the_dm(conn, monkeypatch):
    make_session(conn, "me")
    make_session(conn, "rev", claude_pid=1001)
    store.set_role(conn, "rev", "reviewer")
    other = store.connect()
    other.execute("PRAGMA busy_timeout=0")
    post = store.post_message
    blocked: list[str] = []

    def drop_the_role_first(c, **kwargs):
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            store.set_role(other, "rev", None)
        other.rollback()
        blocked.append(kwargs["to_session"])
        return post(c, **kwargs)

    monkeypatch.setattr(store, "post_message", drop_the_role_first)
    sent = store.post_to_role_holders(
        conn,
        "reviewer",
        from_session="me",
        from_handle=None,
        body="review this",
        project=None,
        urgent=False,
        may_reach=lambda _r: True,
    )
    other.close()

    assert blocked == ["rev"]
    assert [r["session_id"] for r, _mid in sent] == ["rev"]
