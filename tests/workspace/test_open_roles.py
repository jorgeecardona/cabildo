"""open_roles.py: a role that sets ``open = true`` is resumed when the workspace starts."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from lines import PROJECT, assistant, user
from pilot import drive, settle, wait_until

from cabildo import cloud, config, procs, store
from cabildo.workspace import open_roles

HOUR = 3600.0
NOW = time.time()


def _roles(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **specs: config.Role) -> None:
    monkeypatch.setattr(cloud, "project_registry", lambda: {"alpha": {"roots": [str(tmp_path)]}})
    monkeypatch.setattr(config, "role_specs", lambda *_a, **_k: dict(specs))


def _session(sid: str, cwd: str, *, role: str | None = None, seen_ago: float = 5 * HOUR) -> None:
    conn = store.connect()
    store.register_session(conn, sid, cwd=cwd, project=cwd, project_name="alpha")
    if role:
        store.take_role(conn, sid, role)
    conn.execute(
        "UPDATE sessions SET last_seen_at=? WHERE session_id=?", (time.time() - seen_ago, sid)
    )
    conn.commit()
    conn.close()


def _plan(tried=(), open_ids=()):
    conn = store.connect()
    try:
        return open_roles.plan(conn, set(tried), set(open_ids))
    finally:
        conn.close()


def test_a_role_with_open_and_no_holder_is_picked_with_its_last_conversation(
    monkeypatch, tmp_path
) -> None:
    _roles(monkeypatch, tmp_path, pm=config.Role("pm", open=True), docs=config.Role("docs"))
    _session("s1", str(tmp_path), role="pm")
    assert _plan() == [open_roles.Pick("alpha", "pm", "s1", str(tmp_path))]


def test_a_role_without_open_a_live_holder_or_a_per_is_not_picked(monkeypatch, tmp_path) -> None:
    _roles(
        monkeypatch,
        tmp_path,
        held=config.Role("held", open=True),
        values=config.Role("values", open=True, per="project"),
        off=config.Role("off"),
    )
    _session("a", str(tmp_path), role="held", seen_ago=10)  # seen 10 s ago: a live holder
    _session("b", str(tmp_path), role="values")
    _session("c", str(tmp_path), role="off")
    assert _plan() == []
    assert open_roles.wanted() is True


def test_a_role_with_no_conversation_is_picked_without_a_session_id(monkeypatch, tmp_path) -> None:
    _roles(monkeypatch, tmp_path, pm=config.Role("pm", open=True))
    assert _plan() == [open_roles.Pick("alpha", "pm", "")]


def test_a_role_already_tried_or_already_in_a_pane_is_not_picked_again(
    monkeypatch, tmp_path
) -> None:
    _roles(monkeypatch, tmp_path, pm=config.Role("pm", open=True))
    _session("s1", str(tmp_path), role="pm")
    assert _plan(tried={("alpha", "pm")}) == []
    assert _plan(open_ids={"s1"}) == []


def test_wanted_is_false_when_no_role_sets_open(monkeypatch, tmp_path) -> None:
    _roles(monkeypatch, tmp_path, pm=config.Role("pm"))
    assert open_roles.wanted() is False


def test_the_setting_reads_a_bool_only(tmp_path, monkeypatch) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".cabildo").mkdir()
    (tmp_path / ".cabildo" / "config.toml").write_text(
        '[roles.a]\nopen = true\n[roles.b]\nopen = "yes"\n[roles.c]\ntext = "C."\n'
    )
    monkeypatch.setenv("CABILDO_HOME", str(tmp_path / "home"))
    got = config.role_specs(str(tmp_path), "x")
    assert (got["a"].open, got["b"].open, got["c"].open) == (True, False, False)


# --- the app -------------------------------------------------------------------------------------


def test_the_app_resumes_a_role_with_open_one_role_per_tick(
    claude_home, transcript, fake_claude, monkeypatch, tmp_path
) -> None:
    transcript("s1", user("plan the release"), assistant("ok"), mtime=NOW - 6 * HOUR)
    _roles(monkeypatch, tmp_path, pm=config.Role("pm", open=True))
    _session("s1", PROJECT, role="pm")
    monkeypatch.setattr("os.getloadavg", lambda: (0.1, 0.1, 0.1))

    async def scenario(app, pilot) -> None:
        await wait_until(pilot, lambda: app._restored)
        app._open_roles_tick()
        assert await wait_until(pilot, lambda: "s1" in app._open_ids())
        assert ("alpha", "pm") in app._roles_tried
        await settle(app, pilot)
        app._open_roles_tick()  # nothing left to open: no second pane
        await settle(app, pilot)
        assert len(app._panes()) == 1

    drive(monkeypatch, scenario)


def test_the_app_opens_nothing_while_the_load_is_over_the_cores(
    claude_home, transcript, fake_claude, monkeypatch, tmp_path
) -> None:
    transcript("s1", user("plan the release"), assistant("ok"), mtime=NOW - 6 * HOUR)
    _roles(monkeypatch, tmp_path, pm=config.Role("pm", open=True))
    _session("s1", PROJECT, role="pm")
    monkeypatch.setattr("os.getloadavg", lambda: (99.0, 99.0, 99.0))  # before the app starts

    async def scenario(app, pilot) -> None:
        await wait_until(pilot, lambda: app._restored)
        app._open_roles_tick()
        await settle(app, pilot)
        assert app._panes() == [] and app._roles_tried == set()

    drive(monkeypatch, scenario)


def test_a_conversation_another_process_runs_is_not_picked(monkeypatch, tmp_path) -> None:
    _roles(monkeypatch, tmp_path, pm=config.Role("pm", open=True))
    _session("s1", str(tmp_path), role="pm")
    monkeypatch.setattr(procs, "resumes", lambda sid: sid == "s1")  # the daemon's keep runs it
    assert _plan() == []
    monkeypatch.setattr(procs, "resumes", lambda _sid: False)
    assert [p.session_id for p in _plan()] == ["s1"]


def test_a_role_held_by_a_hosted_session_is_picked_to_attach_a_pane(monkeypatch, tmp_path) -> None:
    _roles(monkeypatch, tmp_path, pm=config.Role("pm", open=True))
    _session("s1", str(tmp_path), role="pm", seen_ago=10)  # a live holder
    conn = store.connect()
    try:
        assert open_roles.plan(conn, set(), set()) == []  # not hosted: nothing to attach
        got = open_roles.plan(conn, set(), set(), {"s1"})
        assert got == [open_roles.Pick("alpha", "pm", "s1", str(tmp_path))]
        assert open_roles.plan(conn, set(), {"s1"}, {"s1"}) == []  # a pane shows it
        assert open_roles.plan(conn, {("alpha", "pm")}, set(), {"s1"}) == []  # already tried
    finally:
        conn.close()
