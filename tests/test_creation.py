"""Who created which agent, in the stored tree and in what reads it (LIFE-2)."""

from __future__ import annotations

import time

import pytest

pytest.importorskip("musil")  # Python >=3.12
from musil.machine import Refused

from cabildo import creation_store, finishing, guard, host, lifetime_store, mcp_server, store


@pytest.fixture(autouse=True)
def _transcripts(home, monkeypatch) -> None:
    """Each agent of these tests has a transcript, so a second session of it can start."""
    folder = home / "claude" / "projects" / "-repo"
    folder.mkdir(parents=True)
    for name in ("boss", "child", "grandchild", "cleared", "first", "second"):
        (folder / f"{name}.jsonl").write_text("{}\n")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "claude"))


def _up(conn, conversation: str, pid: int = 0) -> None:
    lifetime_store.seen(conn, conversation, pid)


def _tree(conn) -> None:
    """``boss`` created ``child``, which created ``grandchild``. All three have a session."""
    _up(conn, "boss")
    creation_store.create(conn, "boss", "child")
    _up(conn, "child")
    creation_store.create(conn, "child", "grandchild")
    _up(conn, "grandchild")


def test_the_depth_limit_counts_the_stored_creators(conn):
    _tree(conn)

    assert creation_store.depth(conn, "grandchild") == 2
    with pytest.raises(Refused):
        creation_store.create(conn, "grandchild", "too-deep")


def test_only_the_creator_deletes_and_the_children_move_up(conn):
    _tree(conn)
    lifetime_store.exited(conn, "child", 0)

    with pytest.raises(Refused):
        creation_store.delete(conn, "stranger", "child")
    creation_store.delete(conn, "boss", "child")

    assert creation_store.creator_of(conn, "grandchild") == "boss"
    assert creation_store.children(conn, "boss") == ["grandchild"]


def test_a_resume_of_a_deleted_agent_clears_the_delete(conn):
    _tree(conn)
    lifetime_store.exited(conn, "grandchild", 0)
    creation_store.delete(conn, "child", "grandchild")

    _up(conn, "grandchild")

    assert creation_store.children(conn, "child") == ["grandchild"]


def test_clear_moves_the_creator_and_the_children(conn):
    _up(conn, "boss")
    creation_store.create(conn, "boss", "child", keep=True)
    _up(conn, "child", 4242)
    creation_store.create(conn, "child", "grandchild")

    _up(conn, "cleared", 4242)
    creation_store.cleared(conn, "cleared", 4242)

    assert creation_store.creator_of(conn, "cleared") == "boss"
    assert creation_store.kept(conn, "cleared")
    assert creation_store.creator_of(conn, "grandchild") == "cleared"
    assert "cleared" in store.inbox(conn, "grandchild")[-1]["body"]


def test_a_question_goes_to_the_nearest_running_ancestor_then_to_the_operator(conn):
    _tree(conn)
    for name in ("boss", "child", "grandchild"):
        store.register_session(conn, name, cwd="/w")

    assert 'to="child"' in (guard.deny_question(conn, "grandchild") or "")
    lifetime_store.exited(conn, "child", 0)
    assert 'to="boss"' in (guard.deny_question(conn, "grandchild") or "")
    lifetime_store.exited(conn, "boss", 0)
    assert guard.deny_question(conn, "grandchild") is None
    assert guard.deny_question(conn, "grandchild") is None
    told = [m for m in store.inbox(conn, store.HUMAN_SESSION) if "creator" in m["body"]]
    assert len(told) == 1


def test_a_child_that_a_person_resumed_is_not_ended_for_its_creator(conn):
    _up(conn, "boss")
    creation_store.create(conn, "boss", "child")
    _up(conn, "child")
    record = host.Record(
        id="h1", cwd="/", command=(), pid=1, rows=24, cols=80, started_at=0.0, parent="boss"
    )

    assert finishing._ends_for(conn, "child", record, lambda _p: False) == "boss"
    lifetime_store.exited(conn, "child", 0)
    time.sleep(0.01)
    _up(conn, "child")
    assert finishing._ends_for(conn, "child", record, lambda _p: False) == ""


def test_a_process_that_switches_leaves_its_old_session(conn):
    """``/clear`` or ``/resume`` of another conversation, with the SessionEnd hook lost."""
    _up(conn, "first", 4242)
    conn.execute(
        "INSERT INTO claims (resource, holder_session, acquired_at, expires_at) VALUES (?,?,?,?)",
        ("push:repo", "first", time.time(), time.time() + 600),
    )
    conn.commit()

    _up(conn, "second", 4242)

    open_ = [
        r[0] for r in conn.execute("SELECT conversation FROM life_sessions WHERE ended_at IS NULL")
    ]
    assert open_ == ["second"]
    assert not conn.execute("SELECT 1 FROM claims WHERE holder_session='first'").fetchone()


def test_an_agent_does_not_stop_a_session_it_did_not_create(conn, monkeypatch):
    record = type("R", (), {"id": "h1", "parent": "", "session_id": "child", "pid": 7})()
    killed: list[str] = []
    monkeypatch.setattr("cabildo.host_client.list_sessions", lambda: [record])
    monkeypatch.setattr("cabildo.host_client.kill_session", killed.append)
    creation_store.create(conn, "boss", "child")

    monkeypatch.setattr(mcp_server, "_me", lambda _c: "stranger")
    assert not mcp_server.sibling_kill("h1")["ok"]
    monkeypatch.setattr(mcp_server, "_me", lambda _c: "boss")
    assert mcp_server.sibling_kill("h1")["ok"]
    assert killed == ["h1"]


def test_an_agent_does_not_delete_a_session_another_agent_created(conn, monkeypatch):
    rows = [type("Row", (), {"ids": ("child",)})()]
    creation_store.create(conn, "boss", "child")
    monkeypatch.setattr(mcp_server, "_sessions_select", lambda *_a: ("stranger", "", rows))

    out = mcp_server.sessions_trash(ids=["child"], force=True)

    assert not out["ok"] and "creator" in out["error"]
