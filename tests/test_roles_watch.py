"""roles_watch: a role that must run has no session, or a daemon loop keeps failing."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cabildo import roles_keep, roles_watch, store

T0 = 1_000_000.0


class Loop:
    def __init__(self, error: str = "") -> None:
        self.error = error


@pytest.fixture
def short(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    """The roles that ``short_roles`` says are short, for project ``paas``."""
    found: list[tuple[str, int]] = [("on-call", 1)]
    monkeypatch.setattr(roles_keep, "project_folders", lambda _conn: {"paas": ["/r/paas"]})
    monkeypatch.setattr(roles_keep, "short_roles", lambda _conn, _p, _r: list(found))
    return found


def _watch(sent: list[tuple[str, str]], logs: list[str] | None = None) -> roles_watch.Watchdog:
    return roles_watch.Watchdog(
        (logs if logs is not None else []).append, lambda s, b: sent.append((s, b))
    )


def _keys(conn) -> dict[str, str]:
    return {c["key"]: c["level"] for c in store.active_conditions(conn)}


def test_a_role_short_for_less_than_ten_minutes_says_nothing(conn, short) -> None:
    sent: list[tuple[str, str]] = []
    dog = _watch(sent)
    dog.tick({}, T0)
    dog.tick({}, T0 + roles_watch.DOWN_AFTER - 1)
    assert _keys(conn) == {} and sent == []


def test_a_role_short_for_ten_minutes_raises_a_warning_and_one_notification(conn, short) -> None:
    sent: list[tuple[str, str]] = []
    dog = _watch(sent)
    dog.tick({}, T0)
    dog.tick({}, T0 + roles_watch.DOWN_AFTER)
    dog.tick({}, T0 + roles_watch.DOWN_AFTER + 60)  # still short: refreshed, not announced again
    assert _keys(conn) == {"role-down:paas/on-call": "warn"}
    assert sent == []  # a missing role never opens a desktop notification
    [cond] = store.active_conditions(conn)
    assert "no session for 11 min" in cond["headline"] and "keep = 1" in cond["headline"]


def test_a_role_short_for_an_hour_is_critical(conn, short) -> None:
    dog = _watch([])
    dog.tick({}, T0)
    dog.tick({}, T0 + roles_watch.CRITICAL_AFTER)
    assert _keys(conn) == {"role-down:paas/on-call": "crit"}


def test_the_alert_clears_when_the_role_runs_again(conn, short) -> None:
    dog = _watch([])
    dog.tick({}, T0)
    dog.tick({}, T0 + roles_watch.DOWN_AFTER)
    short.clear()
    dog.tick({}, T0 + roles_watch.DOWN_AFTER + 60)
    assert _keys(conn) == {}  # cleared conditions are not active
    # and a new gap starts counting from zero
    short.append(("on-call", 1))
    dog.tick({}, T0 + roles_watch.DOWN_AFTER + 120)
    assert _keys(conn) == {}


def test_a_loop_that_fails_three_passes_in_a_row_raises_a_critical_alert(conn) -> None:
    sent: list[tuple[str, str]] = []
    dog = _watch(sent)
    keep = Loop("SchemaTooNew: the bus database needs a newer cabildo")
    for i in range(roles_watch.FAILS - 1):
        dog.tick({"keep": keep}, T0 + i)
    assert _keys(conn) == {}
    dog.tick({"keep": keep}, T0 + 10)
    dog.tick({"keep": keep}, T0 + 11)
    assert _keys(conn) == {"daemon-loop:keep": "crit"}
    assert len(sent) == 1
    [cond] = store.active_conditions(conn)
    assert "SchemaTooNew" in cond["headline"] and "cabildo service reload" in cond["advice"]


def test_a_clean_pass_resets_the_count_and_clears_the_alert(conn) -> None:
    dog = _watch([])
    loop = Loop("boom")
    for i in range(roles_watch.FAILS):
        dog.tick({"poke": loop}, T0 + i)
    assert "daemon-loop:poke" in _keys(conn)
    loop.error = ""
    dog.tick({"poke": loop}, T0 + 9)
    assert _keys(conn) == {}
    loop.error = "boom"
    dog.tick({"poke": loop}, T0 + 10)  # one failure after a clean pass: not an alert
    assert _keys(conn) == {}


def test_the_watchdog_never_raises(monkeypatch: pytest.MonkeyPatch, home) -> None:
    logs: list[str] = []

    def broken(_conn):
        msg = "boom"
        raise RuntimeError(msg)

    monkeypatch.setattr(roles_keep, "project_folders", broken)
    _watch([], logs).tick({}, T0)
    assert any("roles watch: RuntimeError: boom" in line for line in logs)


def test_short_roles_names_a_role_with_no_holder_and_skips_one_that_a_process_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from cabildo import config, procs, roles

    holder = roles.Holder
    rows = (
        roles.Row("on-call", "", 0, 1, (), holder("a1", "@a")),
        roles.Row("pm", "", 0, 1, (holder("p1", "@p"),), holder("p1", "@p")),
        roles.Row("docs", "", 0, 0, (), None),
    )
    monkeypatch.setattr(config, "roles_autostart", lambda *_a, **_k: True)
    monkeypatch.setattr(roles, "report", lambda *_a, **_k: rows)
    monkeypatch.setattr(roles_keep, "quiet_holders", lambda *_a, **_k: {})
    monkeypatch.setattr(store, "restarting", lambda *_a, **_k: [])
    monkeypatch.setattr(procs, "resumes", lambda _sid: False)
    conn = SimpleNamespace()
    assert roles_keep.short_roles(conn, "paas", [str(tmp_path)]) == [("on-call", 1)]  # type: ignore[arg-type]
    monkeypatch.setattr(procs, "resumes", lambda sid: sid == "a1")  # a process runs it: not short
    assert roles_keep.short_roles(conn, "paas", [str(tmp_path)]) == []  # type: ignore[arg-type]


def test_the_daemon_asks_for_a_reload_when_newer_code_is_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from cabildo import daemon, upgrade

    asked = threading.Event()
    monkeypatch.setattr(upgrade, "newer_code_installed", lambda _module="": False)
    daemon._reload_when_upgraded(asked)
    assert not asked.is_set()
    monkeypatch.setattr(upgrade, "newer_code_installed", lambda _module="": True)
    daemon._reload_when_upgraded(asked)
    assert asked.is_set()


def test_a_role_that_is_down_is_never_a_desktop_notification_even_when_critical(
    conn, short
) -> None:
    sent: list[tuple[str, str]] = []
    dog = _watch(sent)
    dog.tick({}, T0)
    dog.tick({}, T0 + roles_watch.CRITICAL_AFTER)
    assert _keys(conn) == {"role-down:paas/on-call": "crit"} and sent == []


def test_with_no_workspace_open_nothing_is_checked_and_old_alerts_are_cleared(conn, short) -> None:
    open_now = [True]
    dog = roles_watch.Watchdog(lambda _m: None, None, workspace=lambda: open_now[0])
    dog.tick({}, T0)
    dog.tick({}, T0 + roles_watch.DOWN_AFTER)
    assert _keys(conn) == {"role-down:paas/on-call": "warn"}
    open_now[0] = False  # the person closed their last workspace
    dog.tick({}, T0 + roles_watch.DOWN_AFTER + 60)
    assert _keys(conn) == {}
    dog.tick({}, T0 + 10 * roles_watch.DOWN_AFTER)  # still closed: the timer does not run
    assert _keys(conn) == {}
    open_now[0] = True  # a workspace opens: the 10 minutes start now
    dog.tick({}, T0 + 11 * roles_watch.DOWN_AFTER)
    assert _keys(conn) == {}
    dog.tick({}, T0 + 12 * roles_watch.DOWN_AFTER)
    assert _keys(conn) == {"role-down:paas/on-call": "warn"}


def test_a_failing_loop_still_opens_a_desktop_notification(conn) -> None:
    sent: list[tuple[str, str]] = []
    dog = roles_watch.Watchdog(
        lambda _m: None, lambda s, b: sent.append((s, b)), workspace=lambda: False
    )
    loop = Loop("boom")
    for i in range(roles_watch.FAILS):
        dog.tick({"keep": loop}, T0 + i)
    assert len(sent) == 1 and "keep" in sent[0][0]
