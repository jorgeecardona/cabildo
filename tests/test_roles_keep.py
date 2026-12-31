"""roles_keep: start a session for a role short of its keep."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from cabildo import cloud, config, lifetime_store, procs, roles, roles_keep, store
from cabildo.host import Record
from tests.conftest import make_session


def row(name: str, *, keep: int = 1, running: int = 0, last: str = "") -> roles.Row:
    held = tuple(roles.Holder(f"r{i}", f"@r{i}") for i in range(running))
    return roles.Row(name, "", 0, keep, held, roles.Holder(last, "@last") if last else None)


def spec(**kw: Any) -> config.Role:
    return config.Role("pm", **kw)


def test_a_role_with_no_gap_starts_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "role_specs", lambda *_a, **_k: {"pm": spec()})
    assert roles_keep.plan("alpha", "/r/alpha", (row("pm", keep=1, running=1),), {}) == []


def test_a_role_short_of_keep_continues_its_last_conversation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "role_specs", lambda *_a, **_k: {"pm": spec(model="opus")})
    got = roles_keep.plan("alpha", "/r/alpha", (row("pm", last="abc"),), {"abc": "/r/alpha/sub"})
    assert len(got) == 1
    assert (got[0].resume, got[0].cwd, got[0].model) == ("abc", "/r/alpha/sub", "opus")
    assert got[0].command[1:] == ["--resume", "abc", "--model", "opus"]


def test_a_role_with_no_last_conversation_starts_a_new_one_with_its_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        config, "role_specs", lambda *_a, **_k: {"pm": spec(prompt="Read AGENTS.md")}
    )
    got = roles_keep.plan("alpha", "/r/alpha", (row("pm"),), {})
    assert (got[0].resume, got[0].cwd) == ("", "/r/alpha")
    assert got[0].command[1:] == ["Read AGENTS.md"]


def test_a_new_session_reads_the_goal_of_its_role_before_its_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        config,
        "role_specs",
        lambda *_a, **_k: {"pm": spec(goal="Keep needs sorted.", prompt="Read AGENTS.md")},
    )
    got = roles_keep.plan("alpha", "/r/alpha", (row("pm"),), {})
    assert got[0].command[1:] == ["The goal of your role: Keep needs sorted.\n\nRead AGENTS.md"]


def test_autostart_is_off_unless_the_project_says_true(tmp_path: Path) -> None:
    (tmp_path / ".cabildo").mkdir()
    (tmp_path / ".cabildo" / "config.toml").write_text("[roles]\nautostart = true\n")
    assert config.roles_autostart(str(tmp_path))
    (tmp_path / ".cabildo" / "config.toml").write_text('[roles]\nautostart = "yes"\n')
    assert not config.roles_autostart(str(tmp_path))


class Fake:
    """Stand-ins for the host, the registry and the project's roles."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.started: list[dict[str, Any]] = []
        self.logs: list[str] = []
        (tmp_path / ".git").mkdir()
        monkeypatch.setattr(
            cloud, "project_registry", lambda: {"alpha": {"roots": [str(tmp_path)]}}
        )
        monkeypatch.setattr(config, "roles_autostart", lambda *_a, **_k: True)
        monkeypatch.setattr(config, "role_specs", lambda *_a, **_k: {"pm": spec(), "dev": spec()})
        monkeypatch.setattr(roles, "report", lambda *_a, **_k: (row("pm"), row("dev")))

    def start(self, command: list[str], **kw: Any) -> Record:
        self.started.append({"command": command, **kw})
        return Record("h1", kw["cwd"], tuple(command), 1, 24, 80, 0.0)


def make(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, load: float = 0.5) -> tuple[Fake, Any]:
    fake = Fake(monkeypatch, tmp_path)
    sup = roles_keep.Supervisor(fake.logs.append, fake.start, lambda: load, cores=4)
    return fake, sup


def test_one_session_starts_per_pass_with_the_role_in_its_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake, sup = make(monkeypatch, tmp_path)
    sup.tick(1000.0)
    assert len(fake.started) == 1
    assert fake.started[0]["env"]["CABILDO_ROLE"] == "pm"
    sup.tick(1060.0)
    assert [s["env"]["CABILDO_ROLE"] for s in fake.started] == ["pm", "pm"]


def test_nothing_starts_while_the_load_is_over_the_cores(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake, sup = make(monkeypatch, tmp_path, load=9.0)
    sup.tick(1000.0)
    assert fake.started == []


def test_a_role_that_ends_at_once_is_started_at_most_three_times_an_hour(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake, sup = make(monkeypatch, tmp_path)
    for i in range(10):
        sup.tick(1000.0 + i * 60)
    pm = [s for s in fake.started if s["env"]["CABILDO_ROLE"] == "pm"]
    assert len(pm) == roles_keep.STARTS_PER_HOUR
    assert any("started 3 times in an hour" in m for m in fake.logs)
    sup.tick(1000.0 + 3700)  # an hour later it may start again
    assert len([s for s in fake.started if s["env"]["CABILDO_ROLE"] == "pm"]) == 4


def test_a_failing_start_is_logged_and_does_not_raise(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake, sup = make(monkeypatch, tmp_path)

    def boom(*_a: Any, **_k: Any) -> Record:
        msg = "host down"
        raise RuntimeError(msg)

    sup._start = boom
    sup.tick(1000.0)
    assert any("host down" in m for m in fake.logs)


def test_a_new_session_starts_in_the_folder_of_the_role_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / "apps" / "api").mkdir(parents=True)
    monkeypatch.setattr(config, "role_specs", lambda *_a, **_k: {"pm": spec(paths=("apps/api",))})
    got = roles_keep.plan("alpha", str(tmp_path), (row("pm"),), {})
    assert got[0].cwd == str(tmp_path / "apps" / "api")


def test_a_quiet_holder_with_a_live_process_counts_against_the_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "role_specs", lambda *_a, **_k: {"pm": spec()})
    rows = (row("pm", keep=1, running=0),)
    assert len(roles_keep.plan("alpha", "/r/alpha", rows, {}, {"pm": 0})) == 1
    assert roles_keep.plan("alpha", "/r/alpha", rows, {}, {"pm": 1}) == []


def test_quiet_holders_are_active_sessions_with_a_live_process_not_already_running(
    tmp_path: Path,
) -> None:
    import os

    from cabildo import store
    from tests.conftest import make_session

    conn = store.connect()
    make_session(conn, "quiet", project="/r/alpha", project_name="alpha", claude_pid=os.getpid())
    make_session(conn, "dead", project="/r/alpha", project_name="alpha", claude_pid=2**22 + 7)
    make_session(conn, "seen", project="/r/alpha", project_name="alpha", claude_pid=os.getpid())
    for sid in ("quiet", "dead", "seen"):
        store.set_role(conn, sid, "pm", None)
    pm = roles.Row("pm", "", 0, 1, (roles.Holder("seen", "@seen"),), None)
    assert roles_keep.quiet_holders(conn, "alpha", (pm,)) == {"pm": 1}


def test_project_folders_come_from_the_registry_then_from_the_sessions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from cabildo import store
    from tests.conftest import make_session

    main = tmp_path / "alpha"
    (main / ".git").mkdir(parents=True)
    tree = tmp_path / "alpha-copy"  # a git worktree: .git is a file
    tree.mkdir()
    (tree / ".git").write_text("gitdir: elsewhere")
    pinned = tmp_path / "beta"
    (pinned / ".git").mkdir(parents=True)
    monkeypatch.setattr(cloud, "project_registry", lambda: {"beta": {"roots": [str(pinned)]}})
    conn = store.connect()
    make_session(conn, "a1", project=str(main), project_name="alpha")
    make_session(conn, "a2", project=str(tree), project_name="alpha-copy")
    make_session(conn, "b1", project=str(tmp_path / "gone"), project_name="gone")
    assert roles_keep.project_folders(conn) == {"alpha": [str(main)], "beta": [str(pinned)]}


def test_a_conversation_a_process_already_runs_is_not_resumed_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, conn: Any
) -> None:
    fake, sup = make(monkeypatch, tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    (tmp_path / "claude" / "projects" / "-r").mkdir(parents=True)
    (tmp_path / "claude" / "projects" / "-r" / "abc.jsonl").write_text("{}\n")
    make_session(conn, "abc", project=str(tmp_path), project_name="alpha")
    monkeypatch.setattr(roles, "report", lambda *_a, **_k: (row("pm", last="abc"),))
    monkeypatch.setattr(procs, "resumes", lambda sid: sid == "abc")
    sup.tick(1000.0)
    sup.tick(1060.0)
    assert fake.started == []
    assert [m for m in fake.logs if "already runs as abc" in m] == [
        "roles keep: alpha/pm already runs as abc"
    ]  # logged once, not every pass
    monkeypatch.setattr(procs, "resumes", lambda _sid: False)  # the process ended
    sup.tick(1120.0)
    assert [s["command"][1:3] for s in fake.started] == [["--resume", "abc"]]


def test_a_hosted_session_names_the_conversation_it_resumes() -> None:
    def record(command: tuple[str, ...], session_id: str = "") -> Record:
        return Record("h1", "/r", command, 1, 24, 80, 0.0, session_id=session_id)

    assert record(("claude", "--resume", "abc", "--model", "opus")).claude_id == "abc"
    assert record(("claude", "--resume", "abc"), session_id="xyz").claude_id == "xyz"
    assert record(("claude", "do the thing")).claude_id == ""
    assert record(("claude", "--resume")).claude_id == ""


RECORD = Record("h1", "/r", ("claude",), 1, 24, 80, 0.0)


def test_the_daemon_starts_no_role_while_no_workspace_is_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    open_now = [False]
    started: list[Any] = []
    monkeypatch.setattr(cloud, "project_registry", lambda: {"alpha": {"roots": [str(tmp_path)]}})
    monkeypatch.setattr(roles_keep, "project_folders", lambda _c: {"alpha": [str(tmp_path)]})
    called: list[str] = []
    monkeypatch.setattr(roles_keep.store, "connect", lambda: called.append("connect") or None)
    sup = roles_keep.Supervisor(
        lambda _m: None,
        start=lambda *a, **k: started.append(a) or RECORD,
        workspace=lambda: open_now[0],
    )
    sup.tick(1000.0)
    assert called == [] and started == []  # it did not even open the database
    assert sup.error == ""


def test_the_wait_for_a_workspace_is_on_unless_the_machine_config_turns_it_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CABILDO_HOME", str(tmp_path))
    assert config.roles_wait_for_workspace() is True
    (tmp_path / "config.toml").write_text("[roles]\nautostart_without_workspace = true\n")
    assert config.roles_wait_for_workspace() is False
    (tmp_path / "config.toml").write_text('[roles]\nautostart_without_workspace = "yes"\n')
    assert config.roles_wait_for_workspace() is True  # a wrong type keeps the wait


def with_last_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Fake, Any]:
    """A role whose last session is ``abc``, and a Claude config folder with no transcript."""
    fake, sup = make(monkeypatch, tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setattr(roles, "report", lambda *_a, **_k: (row("pm", last="abc"),))
    monkeypatch.setattr(procs, "resumes", lambda _id: False)
    conn = store.connect()
    make_session(conn, "abc", project=str(tmp_path), project_name="alpha")
    conn.execute("UPDATE sessions SET cwd=?, status='ended' WHERE session_id='abc'",
                 (str(tmp_path),))  # fmt: skip
    conn.commit()
    conn.close()
    return fake, sup


def test_a_last_session_with_no_transcript_is_replaced_by_a_new_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake, sup = with_last_session(monkeypatch, tmp_path)
    sup.tick(1000.0)
    assert "--resume" not in fake.started[0]["command"]


def test_a_last_session_with_a_transcript_is_resumed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake, sup = with_last_session(monkeypatch, tmp_path)
    folder = tmp_path / "claude" / "projects" / "-r-alpha"
    folder.mkdir(parents=True)
    (folder / "abc.jsonl").write_text("{}\n")
    sup.tick(1000.0)
    assert fake.started[0]["command"][1:3] == ["--resume", "abc"]


def test_a_conversation_that_was_ended_on_purpose_is_not_continued(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake, sup = with_last_session(monkeypatch, tmp_path)
    folder = tmp_path / "claude" / "projects" / "-r-alpha"
    folder.mkdir(parents=True)
    (folder / "abc.jsonl").write_text("{}\n")
    conn = store.connect()
    lifetime_store.stop_resuming(conn, "abc")
    conn.close()
    sup.tick(1000.0)
    assert "--resume" not in fake.started[0]["command"]


def test_the_start_limit_is_logged_once_an_hour(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake, sup = make(monkeypatch, tmp_path)
    monkeypatch.setattr(roles, "report", lambda *_a, **_k: (row("pm"),))
    for minute in range(59):
        sup.tick(1000.0 + minute * 60)
    assert len([m for m in fake.logs if "times in an hour" in m]) == 1
