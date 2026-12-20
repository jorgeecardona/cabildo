"""CONNECT-4: a room shared on one laptop is shared on the others, so replies travel back.

``merge_incoming`` sets a room to ``shared`` when it receives a post of it (the wire carries
no scope). ``join_topic`` may change the scope of a room that exists.
"""

from __future__ import annotations

from typing import Any

from cabildo import lan, store
from cabildo import mcp_server as srv
from tests.test_mcp_tools import two_projects  # noqa: F401
from tests.test_pair import _ask, _free_port, machine_a  # noqa: F401


def _row(guid: str, topic: str, body: str = "hi") -> dict[str, Any]:
    return {
        "guid": guid,
        "created_at": 1.0,
        "from_session": "remote-sess",
        "from_handle": "bob",
        "topic": topic,
        "body": body,
        "urgent": False,
    }


def _scope(conn, topic: str) -> str | None:
    ch = store.channel(conn, topic)
    return ch.scope if ch else None


def test_a_post_of_a_shared_room_makes_the_room_shared_here(conn):
    assert _scope(conn, "statsx-room") is None
    assert lan.merge_incoming(conn, [_row("g1", "statsx-room")]) == 1
    assert _scope(conn, "statsx-room") == "shared"


def test_a_local_room_with_no_local_posts_becomes_shared(conn):
    store.ensure_topic(conn, "statsx-room", scope="local")  # a join with the default scope
    assert lan.merge_incoming(conn, [_row("g1", "statsx-room")]) == 1
    assert _scope(conn, "statsx-room") == "shared"


def test_a_reply_in_the_room_goes_back_to_the_laptop_that_shared_it(conn):
    # The incident: the room was local on the second laptop, so its reply never left.
    lan.merge_incoming(conn, [_row("g1", "statsx-room")])
    store.post_message(conn, from_session="me", from_handle=None, body="reply", topic="statsx-room")
    rows, _ = lan.select_all(conn, 0, set(), "nodeB")
    assert [r["body"] for r in rows] == ["reply"]


def test_a_local_room_that_holds_local_posts_is_refused_and_says_so(conn):
    store.ensure_topic(conn, "notes", scope="local")
    store.post_message(conn, from_session="me", from_handle=None, body="mine", topic="notes")
    refused: dict[str, int] = {}
    got = lan.merge_incoming(
        conn, [_row("g1", "notes"), _row("g2", "notes"), _row("g3", "other")], refused=refused
    )
    assert got == 1  # only #other
    assert refused == {"notes": 2}
    assert _scope(conn, "notes") == "local"
    bodies = [r["body"] for r in conn.execute("SELECT body FROM messages WHERE topic='notes'")]
    assert bodies == ["mine"]
    text = lan.refusal_text("notes", 2)
    assert "#notes: 2 post(s) not merged" in text and 'scope="shared"' in text


def test_the_sync_records_which_rooms_were_refused(conn):
    store.ensure_topic(conn, "notes", scope="local")
    store.post_message(conn, from_session="me", from_handle=None, body="mine", topic="notes")
    skipped: dict[str, int] = {}
    lan.merge_incoming(conn, [_row("g1", "notes")], refused=skipped)
    status = lan.SyncStatus(
        1.0, 1, 0, 3, refused=[lan.refusal_text(t, n) for t, n in skipped.items()]
    )
    lan.save_status({"nodeB": status})
    assert lan.load_status()["nodeB"].refused == status.refused


def test_project_channels_and_general_keep_the_scope_their_name_gives(conn):
    store.ensure_topic(conn, "general", scope="local")
    lan.merge_incoming(conn, [_row("g1", "general"), _row("g2", "proj:alpha")])
    assert _scope(conn, "general") == "local"
    assert _scope(conn, "proj:alpha") in (None, "project")


def test_a_wan_post_does_not_change_a_room(conn):
    store.ensure_topic(conn, "statsx-room", scope="local")
    lan.merge_incoming(conn, [_row("g1", "statsx-room")], provenance="wan")
    assert _scope(conn, "statsx-room") == "local"


def test_join_topic_shared_changes_a_room_that_exists(two_projects, monkeypatch):  # noqa: F811
    monkeypatch.setattr(srv, "peers", list)
    two_projects(111)
    assert srv.join_topic("statsx-room")["scope"] == "local"
    res = srv.join_topic("statsx-room", scope="shared")
    assert res["scope"] == "shared" and res["scope_changed"] == {"from": "local", "to": "shared"}


def test_join_topic_without_a_scope_keeps_the_scope_of_a_room(two_projects, monkeypatch):  # noqa: F811
    monkeypatch.setattr(srv, "peers", list)
    two_projects(111)
    srv.join_topic("statsx-room", scope="shared")
    res = srv.join_topic("statsx-room")
    assert res["scope"] == "shared" and "scope_changed" not in res
    back = srv.join_topic("statsx-room", scope="local")
    assert back["scope"] == "local" and back["scope_changed"] == {"from": "shared", "to": "local"}


def test_a_room_shared_on_the_other_laptop_carries_replies_back(home, machine_a, monkeypatch):  # noqa: F811
    """The statsx-room incident, over the real wire: A shares the room, B only joins it."""
    import time

    from cabildo import pair

    proc, port, hello = machine_a
    my_port = _free_port()
    monkeypatch.setattr(lan, "lan_settings", lambda: {"port": my_port})
    svc = lan.start_service(lambda _m: None)
    assert svc is not None
    try:
        pair.join(svc.me, "127.0.0.1", port, hello["pin"], my_port)
        _ask(proc, {"op": "join", "topic": "statsx-room"})  # shared on A
        c = store.connect()
        store.ensure_topic(c, "statsx-room", scope="local")  # B joined with the default scope
        c.commit()
        c.close()
        _ask(proc, {"op": "say", "topic": "statsx-room", "body": "join please"})
        got = None
        end = time.time() + 10
        while time.time() < end:
            svc.sync_once()
            c = store.connect()
            got = c.execute("SELECT 1 FROM messages WHERE body='join please'").fetchone()
            c.close()
            if got:
                break
            time.sleep(0.2)
        c = store.connect()
        try:
            assert got is not None
            assert _scope(c, "statsx-room") == "shared"
            store.post_message(
                c, from_session="sb", from_handle=None, body="joined", topic="statsx-room"
            )
        finally:
            c.close()
        end = time.time() + 10
        while time.time() < end and "joined" not in (_ask(proc, {"op": "bodies"}) or []):
            time.sleep(0.2)
        assert "joined" in (_ask(proc, {"op": "bodies"}) or [])
    finally:
        svc.close()
