"""``max`` on a ``[roles]`` entry: a full role refuses another live conversation."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from cabildo import config, mcp_server, store
from tests.conftest import make_session

SPECS = {
    "pm": config.Role("pm", "Needs.", max=1),
    "backend": config.Role("backend", "Src.", max=2),
    "docs": config.Role("docs", "Docs."),
}


@pytest.fixture(autouse=True)
def _roster(monkeypatch):
    monkeypatch.setattr(config, "role_specs", lambda *a, **k: dict(SPECS))
    monkeypatch.setattr(config, "roles", lambda *a, **k: {n: r.text for n, r in SPECS.items()})


def test_a_singleton_refuses_a_second_session_and_names_the_holder(conn):
    make_session(conn, "one", handle="ana")
    make_session(conn, "two")
    assert store.take_role(conn, "one", "pm", "Needs.") is None
    why = store.take_role(conn, "two", "pm", "Needs.")
    assert why is not None
    assert "role 'pm' is full (1)" in why
    assert "ana" in why
    assert store.held_roles(conn, "two") == frozenset()


def test_a_pool_takes_up_to_max(conn):
    for i in ("a", "b", "c"):
        make_session(conn, i)
    assert store.take_role(conn, "a", "backend") is None
    assert store.take_role(conn, "b", "backend") is None
    assert store.take_role(conn, "c", "backend") is not None


def test_a_role_with_no_limit_never_refuses(conn):
    for i in ("a", "b", "c"):
        make_session(conn, i)
        assert store.take_role(conn, i, "docs") is None


def test_a_freehand_role_never_refuses(conn):
    make_session(conn, "a")
    make_session(conn, "b")
    assert store.take_role(conn, "a", "scribe") is None
    assert store.take_role(conn, "b", "scribe") is None


def test_the_holder_can_take_its_own_role_again(conn):
    make_session(conn, "a")
    assert store.take_role(conn, "a", "pm") is None
    assert store.take_role(conn, "a", "pm") is None


def test_an_ended_holder_is_replaced(conn):
    make_session(conn, "old")
    make_session(conn, "new")
    store.take_role(conn, "old", "pm")
    conn.execute("UPDATE sessions SET status='ended' WHERE session_id='old'")
    conn.commit()
    assert store.take_role(conn, "new", "pm") is None


def test_a_holder_by_tag_counts(conn):
    make_session(conn, "tagged")
    make_session(conn, "other")
    store.log_tag_change(conn, "k", ["tagged"], "pm", "add")
    assert store.take_role(conn, "other", "pm") is not None


def test_one_conversation_under_two_ids_counts_once(conn):
    make_session(conn, "old")
    make_session(conn, "new")
    store.log_tag_change(conn, "conv", ["old", "new"], "pm", "add")
    store.log_tag_change(conn, "conv", ["old", "new"], "backend", "add")
    assert len(store.role_holders(conn, "pm", "alpha")) == 1
    assert store.take_role(conn, "new", "pm") is None


def test_the_limit_is_per_project(conn):
    make_session(conn, "a", project="/repo/alpha", project_name="alpha")
    make_session(conn, "b", project="/repo/beta", project_name="beta")
    assert store.take_role(conn, "a", "pm") is None
    assert store.take_role(conn, "b", "pm") is None


def test_a_paired_machines_session_is_not_counted(conn):
    make_session(conn, "me")
    make_session(conn, "far")
    conn.execute("UPDATE sessions SET client='lan:abcd1234' WHERE session_id='far'")
    conn.commit()
    store.set_role(conn, "far", "pm")
    assert store.take_role(conn, "me", "pm") is None


def test_two_sessions_taking_a_singleton_at_once_cannot_both_win(conn):
    ids = [f"s{i}" for i in range(6)]
    for i in ids:
        make_session(conn, i)
    results: dict[str, str | None] = {}
    barrier = threading.Barrier(len(ids))

    def take(sid: str) -> None:
        c = store.connect()
        try:
            barrier.wait()
            results[sid] = store.take_role(c, sid, "pm")
        finally:
            c.close()

    threads = [threading.Thread(target=take, args=(i,)) for i in ids]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(r is None for r in results.values()) == 1


def test_an_agent_cannot_tag_a_session_into_a_full_role(conn):
    make_session(conn, "holder")
    make_session(conn, "target")
    store.take_role(conn, "holder", "pm")
    row = SimpleNamespace(ids=("target",))
    why = mcp_server._role_tag_refusal([row], ["pm"])
    assert why is not None
    assert "full" in why


def test_an_agent_may_tag_a_session_into_a_role_with_room_or_an_ordinary_tag(conn):
    make_session(conn, "holder")
    make_session(conn, "target")
    store.take_role(conn, "holder", "pm")
    row = SimpleNamespace(ids=("target",))
    assert mcp_server._role_tag_refusal([row], ["backend", "wip"]) is None


def test_a_conversation_off_the_bus_is_not_checked(conn):
    row = SimpleNamespace(ids=("nobody",))
    assert mcp_server._role_tag_refusal([row], ["pm"]) is None


def test_sibling_start_refuses_a_full_role_before_it_starts_anything(conn, monkeypatch, tmp_path):
    make_session(conn, "holder", project=str(tmp_path), project_name=tmp_path.name)
    make_session(conn, "me", project=str(tmp_path), project_name=tmp_path.name)
    store.take_role(conn, "holder", "pm")
    monkeypatch.setattr(mcp_server, "_me", lambda _conn: "me")
    started: list[dict] = []
    monkeypatch.setattr("cabildo.siblings.start", lambda **kw: started.append(kw))
    out = mcp_server.sibling_start(cwd=str(tmp_path), role="pm")
    assert out["ok"] is False and "full" in out["error"]
    assert started == []


def test_sibling_start_with_a_role_and_no_cwd_starts_in_its_first_path(conn, monkeypatch, tmp_path):
    from types import SimpleNamespace

    (tmp_path / ".git").mkdir()
    (tmp_path / "apps" / "api").mkdir(parents=True)
    make_session(conn, "me", project=str(tmp_path), project_name=tmp_path.name)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mcp_server, "_me", lambda _conn: "me")
    specs = {"api": config.Role("api", "Api.", paths=("apps/api",))}
    monkeypatch.setattr(config, "role_specs", lambda *_a, **_k: dict(specs))
    started: list[dict] = []

    def fake_start(**kw):
        started.append(kw)
        return SimpleNamespace(id="h1", pid=1, cwd=kw["cwd"])

    monkeypatch.setattr("cabildo.siblings.start", fake_start)
    out = mcp_server.sibling_start(role="api")
    assert out["ok"] is True
    assert started[0]["cwd"] == str(tmp_path / "apps" / "api")
    assert mcp_server.sibling_start(role="api", cwd=str(tmp_path))["ok"] is True
    assert started[1]["cwd"] == str(tmp_path)  # an explicit cwd wins


def test_sibling_start_refuses_a_role_that_acts_on_others(conn, monkeypatch, tmp_path):
    make_session(conn, "me", project=str(tmp_path), project_name=tmp_path.name)
    monkeypatch.setattr(mcp_server, "_me", lambda _conn: "me")
    specs = {"lead": config.Role("lead", "Leads.", restart=("*",))}
    monkeypatch.setattr(config, "role_specs", lambda *_a, **_k: dict(specs))
    started: list[dict] = []
    monkeypatch.setattr("cabildo.siblings.start", lambda **kw: started.append(kw))
    out = mcp_server.sibling_start(cwd=str(tmp_path), role="lead")
    assert out["ok"] is False and "act on other sessions" in out["error"]
    assert started == []


def test_sibling_start_refuses_bypass_permissions(conn, monkeypatch, tmp_path):
    make_session(conn, "me", project=str(tmp_path), project_name=tmp_path.name)
    monkeypatch.setattr(mcp_server, "_me", lambda _conn: "me")
    started: list[dict] = []
    monkeypatch.setattr("cabildo.siblings.start", lambda **kw: started.append(kw))
    out = mcp_server.sibling_start(cwd=str(tmp_path), permission_mode="bypassPermissions")
    assert out["ok"] is False and "without a prompt" in out["error"]
    assert started == []


def test_a_tag_that_names_a_role_that_acts_on_others_is_refused(conn, monkeypatch, tmp_path):
    from types import SimpleNamespace

    make_session(conn, "target", project=str(tmp_path), project_name=tmp_path.name)
    specs = {"lead": config.Role("lead", "Leads.", restart=("*",))}
    monkeypatch.setattr(config, "role_specs", lambda *_a, **_k: dict(specs))
    row = SimpleNamespace(ids=("target",))
    assert "act on other sessions" in (mcp_server._role_tag_refusal([row], ["lead"]) or "")
