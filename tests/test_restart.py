"""restart: a session, or a role with permission, ends a hosted session and starts a new one."""

from __future__ import annotations

import time
from typing import Any

import pytest

from cabildo import config, host, host_client, restart, store
from tests.conftest import make_session


def role(**kw: Any) -> config.Role:
    return config.Role(kw.pop("name", "pm"), **kw)


def record(pid: int = 4242, session_id: str = "") -> host.Record:
    return host.Record(
        id="h1", cwd="/r/alpha", command=("claude",), pid=pid, rows=24, cols=80,
        started_at=0.0, session_id=session_id,
    )  # fmt: skip


class World:
    """Two sessions of project alpha: pm (pid 4242) and dev (pid 4343)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, specs: dict[str, config.Role]) -> None:
        self.conn = store.connect()
        for sid, name, pid in (("pm1", "pm", 4242), ("dev1", "dev", 4343)):
            make_session(
                self.conn, sid, project="/r/alpha", project_name="alpha", claude_pid=pid,
                handle=f"{name}-handle",
            )  # fmt: skip
            store.set_role(self.conn, sid, name, "does " + name)
        monkeypatch.setattr(config, "role_specs", lambda *_a, **_k: specs)
        self.hosted = {4242: record(4242), 4343: record(4343)}
        monkeypatch.setattr(host_client, "list_sessions", lambda: list(self.hosted.values()))

    def ask(self, caller: str, target: str = "", note: str = "") -> restart.Asked:
        return restart.ask(self.conn, caller, target, note, spawn=False)


def world(monkeypatch: pytest.MonkeyPatch, **specs: config.Role) -> World:
    return World(monkeypatch, specs)


def test_a_role_with_self_restarts_its_own_session(monkeypatch: pytest.MonkeyPatch) -> None:
    w = world(monkeypatch, pm=role(restart=("self",)))
    asked = w.ask("pm1", note="continue the release plan")
    assert (asked.session_id, asked.role, asked.itself) == ("pm1", "pm", True)
    logged = w.conn.execute("SELECT * FROM restarts WHERE id=?", (asked.restart_id,)).fetchone()
    assert (logged["project"], logged["role"], logged["status"]) == ("alpha", "pm", "running")
    assert logged["note"] == "continue the release plan"


def test_a_role_without_self_may_not_restart_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    w = world(monkeypatch, pm=role(restart=("dev",)))
    with pytest.raises(restart.Refused, match=r'restart = \["self"\]'):
        w.ask("pm1")


def test_a_role_restarts_another_by_role_handle_or_session_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = world(monkeypatch, pm=role(restart=("dev",)), dev=role(name="dev"))
    for target in ("dev", "@dev-handle", "dev1"):
        assert w.ask("pm1", target).session_id == "dev1"


def test_a_star_restarts_any_other_role_but_not_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    w = world(monkeypatch, pm=role(restart=("*",)))
    assert w.ask("pm1", "dev").session_id == "dev1"
    with pytest.raises(restart.Refused):
        w.ask("pm1")


def test_a_role_not_listed_may_not_restart_another(monkeypatch: pytest.MonkeyPatch) -> None:
    w = world(monkeypatch, pm=role(restart=("qa",)))
    with pytest.raises(restart.Refused, match="may not restart the role 'dev'"):
        w.ask("pm1", "dev")


def test_a_session_that_is_not_hosted_cannot_be_restarted(monkeypatch: pytest.MonkeyPatch) -> None:
    w = world(monkeypatch, pm=role(restart=("self",)))
    w.hosted.pop(4242)
    with pytest.raises(restart.Refused, match="not hosted"):
        w.ask("pm1")


def test_a_session_with_no_role_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    w = world(monkeypatch, pm=role(restart=("self",)))
    store.set_role(w.conn, "pm1", None)
    with pytest.raises(restart.Refused, match="no role"):
        w.ask("pm1")


def test_a_target_in_another_project_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    w = world(monkeypatch, pm=role(restart=("*",)))
    make_session(w.conn, "x1", project="/r/beta", project_name="beta", claude_pid=1)
    store.set_role(w.conn, "x1", "ops", "")
    with pytest.raises(restart.Refused, match="no live session"):
        w.ask("pm1", "x1")


def test_two_holders_of_a_role_need_a_session_id(monkeypatch: pytest.MonkeyPatch) -> None:
    w = world(monkeypatch, pm=role(restart=("*",)))
    make_session(w.conn, "dev2", project="/r/alpha", project_name="alpha", claude_pid=4444)
    store.set_role(w.conn, "dev2", "dev", "")
    with pytest.raises(restart.Refused, match="matches 2 sessions"):
        w.ask("pm1", "dev")


def test_a_role_restarts_at_most_three_times_an_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    w = world(monkeypatch, pm=role(restart=("self",)))
    for _ in range(restart.RESTARTS_PER_HOUR):
        w.ask("pm1")
    with pytest.raises(restart.Refused, match="3 times"):
        w.ask("pm1")


def test_the_first_message_has_the_handoff_the_note_and_the_role_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = world(monkeypatch, pm=role(restart=("self",), prompt="Read the needs first."))
    old = store.get_session(w.conn, "pm1")
    assert old is not None
    text = restart.first_message(w.conn, old, "finish the export plan", "pm1")
    assert "role pm again" in text
    assert "restarted by itself" in text
    assert "Do this first: finish the export plan" in text
    assert text.endswith("Read the needs first.")


def test_the_first_message_has_the_goal_of_the_role(monkeypatch: pytest.MonkeyPatch) -> None:
    w = world(monkeypatch, pm=role(restart=("self",), goal="Keep needs sorted."))
    old = store.get_session(w.conn, "pm1")
    assert old is not None
    assert "The goal of this role: Keep needs sorted." in restart.first_message(
        w.conn, old, "", "pm1"
    )


def test_the_worker_closes_the_old_session_and_starts_a_new_one_with_the_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = world(monkeypatch, pm=role(restart=("self",), model="opus"))
    killed: list[str] = []
    started: list[dict[str, Any]] = []
    monkeypatch.setattr(host_client, "kill_session", killed.append)
    monkeypatch.setattr(restart, "_alive", lambda _pid: False)

    def start(command: list[str], **kw: Any) -> host.Record:
        started.append({"command": command, **kw})
        return record(1)

    monkeypatch.setattr(host_client, "start_session", start)
    asked = w.ask("pm1", note="go on")
    detail = restart.run(w.conn, asked.restart_id)
    assert killed == ["h1"]
    assert (store.get_session(w.conn, "pm1") or {})["status"] == "ended"
    assert started[0]["cwd"] == "/r/alpha"
    assert started[0]["env"]["CABILDO_ROLE"] == "pm"
    assert started[0]["command"][1] == "--session-id"
    assert started[0]["command"][3:5] == ["--model", "opus"]
    assert "Do this first: go on" in started[0]["command"][-1]
    assert "started" in detail


def test_the_worker_records_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    w = world(monkeypatch, pm=role(restart=("self",)))
    asked = w.ask("pm1")
    w.hosted.clear()  # the session is gone before the worker runs
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    assert restart.main([str(asked.restart_id)]) == 1
    logged = w.conn.execute("SELECT * FROM restarts WHERE id=?", (asked.restart_id,)).fetchone()
    assert logged["status"] == "failed"
    assert "no longer hosted" in logged["detail"]


def test_a_role_with_a_restart_in_progress_is_listed_for_the_keep_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = world(monkeypatch, pm=role(restart=("self",)))
    w.ask("pm1")
    assert store.restarting(w.conn, "alpha") == {"pm"}
    assert store.restarting(w.conn, "alpha", now=time.time() + store.RESTART_STALE + 1) == set()
