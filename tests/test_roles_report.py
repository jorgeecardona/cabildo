"""``roles.report``: the declared roles against who holds them now."""

from __future__ import annotations

import pytest

from cabildo import config, mcp_server, roles, standup, store
from tests.conftest import make_session

SPECS = {
    "pm": config.Role("pm", "Needs.", max=1, keep=1, model="opus"),
    "backend": config.Role("backend", "Src.", max=2, keep=2),
    "docs": config.Role("docs", "Docs."),
}


@pytest.fixture(autouse=True)
def _roster(monkeypatch):
    monkeypatch.setattr(config, "role_specs", lambda *a, **k: dict(SPECS))
    monkeypatch.setattr(config, "roles", lambda *a, **k: {n: r.text for n, r in SPECS.items()})


def _rows(conn):
    return {r.name: r for r in roles.report(conn, "/repo/alpha", "alpha")}


def test_every_declared_role_has_a_row_in_file_order(conn):
    assert [r.name for r in roles.report(conn, "/repo/alpha", "alpha")] == ["pm", "backend", "docs"]


def test_running_holders_and_the_gap(conn):
    make_session(conn, "a", handle="ana")
    make_session(conn, "b")
    store.take_role(conn, "a", "backend")
    rows = _rows(conn)
    assert [h.name for h in rows["backend"].running] == ["@ana"]
    assert rows["backend"].gap == 1
    assert rows["pm"].running == () and rows["pm"].gap == 1
    assert rows["docs"].gap == 0 and not rows["docs"].over


def test_a_tag_holder_is_running(conn):
    make_session(conn, "a")
    store.log_tag_change(conn, "k", ["a"], "pm", "add")
    assert [h.id for h in _rows(conn)["pm"].running] == ["a"]


def test_a_person_can_put_a_role_over_its_limit(conn):
    make_session(conn, "a")
    make_session(conn, "b")
    store.take_role(conn, "a", "pm")
    store.log_tag_change(conn, "kb", ["b"], "pm", "add")
    assert _rows(conn)["pm"].over is True


def test_the_last_holder_of_a_role_nobody_holds_now(conn):
    make_session(conn, "old", handle="olga")
    store.take_role(conn, "old", "pm")
    conn.execute("UPDATE sessions SET status='ended' WHERE session_id='old'")
    conn.commit()
    row = _rows(conn)["pm"]
    assert row.running == ()
    assert row.last is not None and row.last.id == "old"


def test_the_last_holder_by_tag_is_the_newest_id_of_its_conversation(conn):
    make_session(conn, "first")
    make_session(conn, "second")
    store.log_tag_change(conn, "conv", ["first", "second"], "pm", "add")
    conn.execute("UPDATE sessions SET status='ended'")
    conn.commit()
    last = _rows(conn)["pm"].last
    assert last is not None and last.id == "second"


def test_a_removed_tag_is_not_the_last_holder(conn):
    make_session(conn, "a")
    store.log_tag_change(conn, "k", ["a"], "pm", "add")
    store.log_tag_change(conn, "k", ["a"], "pm", "remove")
    conn.execute("UPDATE sessions SET status='ended'")
    conn.commit()
    assert _rows(conn)["pm"].last is None


def test_another_projects_holder_is_not_listed(conn):
    make_session(conn, "x", project="/repo/beta", project_name="beta")
    store.log_tag_change(conn, "k", ["x"], "pm", "add")
    assert _rows(conn)["pm"].running == ()
    assert _rows(conn)["pm"].last is None


def test_no_project_gives_no_rows(conn):
    assert roles.report(conn, None, None) == ()


def test_the_line_names_the_gap_and_the_holders(conn):
    make_session(conn, "a", handle="ana")
    store.take_role(conn, "a", "backend")
    assert roles.line(_rows(conn)["backend"]) == ("backend 1/2 · keep 2 · 1 short · held by @ana")
    assert roles.line(_rows(conn)["docs"]) == "docs 0"


def test_standup_lists_the_roles_of_each_active_project(conn):
    make_session(conn, "a", handle="ana")
    store.take_role(conn, "a", "pm")
    data = standup.collect(conn, hours=1)
    assert data["roles"]["alpha"][0] == "pm 1/1 · keep 1 · model opus · held by @ana"
    assert "roles in alpha:" in standup.render(data)


def test_the_roles_tool_answers_for_the_callers_project(conn, monkeypatch):
    make_session(conn, "me", handle="ana")
    store.take_role(conn, "me", "pm")
    monkeypatch.setattr(mcp_server, "_me", lambda _conn: "me")
    out = mcp_server.roles_tool()
    pm = next(r for r in out["roles"] if r["name"] == "pm")
    assert out["project"] == "alpha"
    assert pm["running"] == [{"id": "me", "name": "@ana", "model": ""}] and pm["gap"] == 0
    assert "pm 1/1" in out["text"]


def test_the_preferred_model_and_the_holders_off_it(conn):
    make_session(conn, "a", handle="ana")
    make_session(conn, "b", handle="bo")
    store.set_session_model(conn, "a", "claude-opus-5-5")
    store.set_session_model(conn, "b", "claude-sonnet-5-5")
    store.log_tag_change(conn, "ka", ["a"], "pm", "add")
    store.log_tag_change(conn, "kb", ["b"], "pm", "add")
    row = _rows(conn)["pm"]
    assert row.model == "opus"
    assert [h.name for h in row.off_model] == ["@bo"]
    assert roles.line(row).endswith("held by @bo (claude-sonnet-5-5, wants opus), @ana")
    assert "model opus" in roles.line(row)


def test_a_role_with_no_model_marks_nobody(conn):
    make_session(conn, "a")
    store.set_session_model(conn, "a", "claude-sonnet-5-5")
    store.take_role(conn, "a", "docs")
    assert _rows(conn)["docs"].off_model == ()


def test_the_roles_tool_names_the_preferred_model_and_who_is_off_it(conn, monkeypatch):
    make_session(conn, "me", handle="ana")
    store.set_session_model(conn, "me", "claude-sonnet-5-5")
    store.take_role(conn, "me", "pm")
    monkeypatch.setattr(mcp_server, "_me", lambda _conn: "me")
    pm = next(r for r in mcp_server.roles_tool()["roles"] if r["name"] == "pm")
    assert pm["model"] == "opus" and pm["off_model"] == ["me"]


def test_the_line_names_the_folders_of_a_role_only_when_it_has_some():
    plain = roles.Row("docs", "Docs.", 0, 0, ())
    with_paths = roles.Row("api", "Api.", 1, 0, (), paths=("apps/api", "packages/core"))
    assert roles.line(plain) == "docs 0"
    assert roles.line(with_paths) == "api 0/1 · apps/api, packages/core"
