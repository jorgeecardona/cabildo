"""LIFE-4: ``cabildo restart-all`` restarts idle hosted sessions on the same conversation."""

from __future__ import annotations

import argparse
from types import SimpleNamespace

import pytest

from cabildo import cli, host, host_client, lifetime_store, restart_all, store
from tests.conftest import make_session

WORK = "/work"  # a folder that need not exist: the command only prints it
TMP = "/tmp"  # noqa: S108  a folder that exists


def record(host_id: str, conversation: str, pid: int, cwd: str = TMP) -> host.Record:
    return host.Record(
        id=host_id,
        cwd=cwd,
        command=("claude", "--session-id", conversation),
        pid=pid,
        rows=24,
        cols=80,
        started_at=0.0,
        session_id=conversation,
    )


@pytest.fixture
def world(home, conn, monkeypatch, tmp_path):
    """Sessions in the host, a fake ``kill`` and ``start``, and transcripts on disk."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(lifetime_store, "has_transcript", lambda c, *_a: c != "no-file")
    (tmp_path / ".claude" / "projects" / "p").mkdir(parents=True)
    for name in ("idle-1", "idle-2", "busy", "asks", "marked", "no-file"):
        (tmp_path / ".claude" / "projects" / "p" / f"{name}.jsonl").write_text("{}")
    killed: list[str] = []
    started: list[dict] = []
    monkeypatch.setattr(host_client, "kill_session", killed.append)

    def start(command, **kwargs):
        started.append({"command": list(command), **kwargs})

    def seed(name: str, *actions: str, pid: int = 100) -> host.Record:
        make_session(conn, name)
        for action in ("start" if name == "no-file" else "resume", *actions):
            lifetime_store.apply(conn, name, action)
        return record(f"h-{name}", name, pid)

    return SimpleNamespace(killed=killed, started=started, seed=seed, conn=conn, start=start)


def run(w, records, **kwargs):
    return restart_all.run(
        w.conn,
        records=lambda: records,
        start=w.start,
        alive=lambda _pid: False,
        own=kwargs.pop("own", set()),
        **kwargs,
    )


def test_an_idle_session_is_restarted_and_a_busy_one_is_left(world):
    idle = world.seed("idle-1", "rest", pid=11)
    working = world.seed("busy", "prompt", pid=12)
    asking = world.seed("asks", "rest", "wait", pid=13)

    result = run(world, [idle, working, asking])

    assert [i.conversation for i in result.restarted] == ["idle-1"]
    assert {i.conversation: i.why for i in result.later} == {
        "busy": "working",
        "asks": "waiting at a prompt",
    }
    assert world.killed == ["h-idle-1"]  # the other two were not touched


def test_the_same_conversation_comes_back_in_the_host(world):
    idle = world.seed("idle-1", "rest", pid=11)
    store.set_role(world.conn, "idle-1", "backend", None)

    run(world, [idle])

    (started,) = world.started
    assert started["command"][1:3] == ["--resume", "idle-1"]
    assert started["env"]["CABILDO_ROLE"] == "backend"
    assert started["keep"] is True


def test_the_end_is_on_purpose_so_nobody_is_told_of_a_crash(world):
    idle = world.seed("idle-1", "rest", pid=11)

    run(world, [idle])

    life = world.conn.execute(
        "SELECT state FROM life_sessions WHERE conversation='idle-1' ORDER BY id"
    ).fetchall()
    assert next(r["state"] for r in life) == "ended"
    assert lifetime_store.unreported(world.conn) == []


def test_a_session_that_cannot_be_restarted_says_why(world):
    marked = world.seed("marked", "rest", pid=11)
    lifetime_store.stop_resuming(world.conn, "marked")
    no_file = world.seed("no-file", "rest", pid=12)
    unknown = record("h-new", "", 13)

    result = run(world, [marked, no_file, unknown], dry_run=True)

    assert {i.host_id: i.why for i in result.cannot} == {
        "h-marked": "marked do not resume",
        "h-no-file": "no transcript to resume",
        "h-new": "no conversation id yet",
    }
    assert result.restarted == []


def test_a_session_whose_folder_is_gone_is_not_ended(world):
    gone = record("h-gone", "idle-1", 11, cwd="/no/such/folder")
    world.seed("idle-1", "rest", pid=11)

    result = run(world, [gone])

    assert [i.why for i in result.cannot] == ["its folder is gone: /no/such/folder"]
    assert world.killed == []


def test_a_dry_run_only_lists(world):
    idle = world.seed("idle-1", "rest", pid=11)

    result = run(world, [idle], dry_run=True)

    assert [i.conversation for i in result.restarted] == ["idle-1"]
    assert world.killed == [] and world.started == []


def test_the_session_that_runs_the_command_is_left_for_later(world):
    mine = world.seed("idle-1", "rest", pid=11)

    result = run(world, [mine], own={11})

    assert [i.why for i in result.later] == ["it runs this command"]
    assert world.killed == []


def test_a_session_that_is_not_idle_any_more_is_left(world, monkeypatch):
    idle = world.seed("idle-1", "rest", pid=11)
    original = restart_all.plan

    def stale(conn, records, own=None):
        out = original(conn, records, own=own)
        lifetime_store.apply(conn, "idle-1", "prompt")  # a turn starts after the plan
        return out

    monkeypatch.setattr(restart_all, "plan", stale)
    result = run(world, [idle])

    assert result.restarted == [] and [i.why for i in result.later] == ["no longer idle"]
    assert world.killed == []


def test_wait_restarts_a_busy_session_once_it_is_idle(world):
    busy = world.seed("busy", "prompt", pid=11)
    passes: list[int] = []

    def sleep(_seconds: float) -> None:
        passes.append(1)
        lifetime_store.apply(world.conn, "busy", "rest")

    result = restart_all.run(
        world.conn,
        wait=600.0,
        records=lambda: [busy],
        start=world.start,
        alive=lambda _pid: False,
        own=set(),
        sleep=sleep,
    )

    assert [i.conversation for i in result.restarted] == ["busy"]
    assert result.later == [] and len(passes) == 1
    assert world.killed == ["h-busy"]


def test_a_process_that_does_not_exit_is_reported_and_not_started_again(world, monkeypatch):
    idle = world.seed("idle-1", "rest", pid=11)
    monkeypatch.setattr(restart_all, "EXIT_WAIT", 0.0)

    result = restart_all.run(
        world.conn,
        records=lambda: [idle],
        start=world.start,
        alive=lambda _pid: True,
        own=set(),
    )

    assert [i.why for i in result.failed] == ["the process did not exit"]
    assert world.started == []


def test_the_command_prints_the_three_lists(monkeypatch, capsys, home):
    item = restart_all.Item("h1", "abcdef123456", WORK, "backend")
    result = restart_all.Result(
        restarted=[item],
        later=[restart_all.Item("h2", "busybusy", WORK, "", "working")],
        cannot=[restart_all.Item("h3", "", WORK, "", "no conversation id yet")],
    )
    monkeypatch.setattr(restart_all, "run", lambda *_a, **_k: result)

    code = cli.cmd_restart_all(argparse.Namespace(list=False, wait=0.0))

    out = capsys.readouterr().out
    assert code == 0
    assert "restarted: 1\n  abcdef12 [backend] /work" in out
    assert "left for later (busy): 1\n  busybusy /work: working" in out
    assert "cannot restart: 1" in out and "no conversation id yet" in out
    assert "--wait" in out


def test_the_daemon_is_not_restarted(world, monkeypatch):
    from cabildo import service

    called: list[str] = []
    for name in ("restart", "stop", "start"):
        if hasattr(service, name):
            monkeypatch.setattr(service, name, lambda *a, _n=name, **k: called.append(_n))
    run(world, [world.seed("idle-1", "rest", pid=11)])

    assert called == []


def test_a_session_started_with_session_id_is_known_by_that_id():
    rec = host.Record(
        id="h",
        cwd=TMP,
        command=("claude", "--session-id", "abc"),
        pid=1,
        rows=24,
        cols=80,
        started_at=0.0,
    )

    assert rec.claude_id == "abc"


def test_a_session_with_no_id_in_the_host_is_found_by_its_process(world):
    make_session(world.conn, "conv-x", claude_pid=4242)
    world.conn.commit()
    plain = host.Record(
        id="h-plain", cwd=TMP, command=("claude",), pid=4242, rows=24, cols=80, started_at=0.0
    )
    stranger = host.Record(
        id="h-none", cwd=TMP, command=("claude",), pid=999999, rows=24, cols=80, started_at=0.0
    )

    assert restart_all.conversation_of(world.conn, plain) == "conv-x"
    assert restart_all.conversation_of(world.conn, stranger) == ""
