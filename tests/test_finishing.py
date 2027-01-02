"""A started session ends once its starter has the answer (GC-5)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from cabildo import creation_store, finishing, siblings, store
from cabildo.host import Record

PID = 4242


def _record(cwd: str) -> Record:
    return Record(
        id="h1",
        cwd=cwd,
        command=("claude",),
        pid=PID,
        rows=24,
        cols=80,
        started_at=0.0,
        parent="boss",
    )


def _sessions(conn) -> None:
    store.register_session(conn, "boss", cwd="/x", project="/x", project_name="x")
    store.register_session(conn, "child", cwd="/y", project="/x", project_name="x", claude_pid=PID)


def _say(conn, body: str, sender: str = "child", to: str = "boss") -> int:
    return store.post_message(conn, from_session=sender, from_handle=None, body=body, to_session=to)


def _tick(
    conn, cwd: str = "/nonexistent", *, idle: bool = True, idle_for: float | None = None
) -> list[str]:
    """One tick. ``idle_for`` is how many seconds the child has been idle (default: a little
    over ``QUIET``, far under the hours of the idle rule).
    """
    seconds = (finishing.QUIET + 100 if idle else 0.0) if idle_for is None else idle_for
    killed: list[str] = []
    finishing.tick(
        conn,
        sessions=lambda: [_record(cwd)],
        kill=killed.append,
        ends=lambda _pid: True,
        is_idle=lambda _s, _p, _w, quiet=finishing.QUIET: seconds >= quiet,
        alive=lambda _pid: False,
    )
    return killed


def test_it_ends_only_after_the_starter_read_an_answer(conn):
    _sessions(conn)
    assert _tick(conn) == []  # nothing said yet
    mid = _say(conn, "done: sha abc")
    assert _tick(conn) == []  # not read
    store.mark_read(conn, "boss", message_ids=[mid])
    assert _tick(conn, idle=False) == []
    assert _tick(conn) == ["h1"]
    assert "ended" in store.inbox(conn, "boss")[-1]["body"]


def test_a_question_or_a_new_task_keeps_it(conn):
    _sessions(conn)
    store.mark_read(conn, "boss", message_ids=[_say(conn, "which file?")])
    assert _tick(conn) == []
    store.mark_read(conn, "boss", message_ids=[_say(conn, "done")])
    _say(conn, "now the next one", sender="boss", to="child")
    assert _tick(conn) == []


def test_an_agent_cannot_keep_what_it_starts(monkeypatch, conn):
    monkeypatch.setattr(siblings.host_client, "list_sessions", list)
    monkeypatch.setattr(siblings.host_client, "start_session", lambda _c, **_kw: None)
    for keep in (False, True):
        siblings.start(parent_id="boss", cwd="/", keep=keep)

    created = creation_store.children(conn, "boss")
    assert [creation_store.kept(conn, c) for c in created] == [False, False]


def test_a_role_declared_with_keep_keeps_the_session_it_starts(monkeypatch, conn):
    from cabildo import config

    spec = config.Role(name="ops", keep=1)
    monkeypatch.setattr(config, "role_specs", lambda *_a, **_k: {"ops": spec})
    monkeypatch.setattr(siblings.host_client, "list_sessions", list)
    monkeypatch.setattr(siblings.host_client, "start_session", lambda _c, **_kw: None)

    siblings.start(parent_id="boss", cwd="/", role="ops")

    (child,) = creation_store.children(conn, "boss")
    assert creation_store.kept(conn, child)


def _child_row(conn) -> None:
    """The creation tree says boss created child, as ``siblings.start`` records it."""
    creation_store.create(conn, "boss", "child")


def test_it_ends_when_its_creator_has_no_session_and_tells_the_operator(conn):
    _sessions(conn)
    _child_row(conn)
    conn.execute("UPDATE sessions SET status='ended' WHERE session_id='boss'")
    conn.commit()

    assert _tick(conn, idle=False) == []  # working: it goes on
    assert _tick(conn) == ["h1"]
    told = store.inbox(conn, store.HUMAN_SESSION)[-1]["body"]
    assert "its creator has no session" in told


def test_it_ends_after_hours_idle_with_no_open_question(conn):
    _sessions(conn)
    _child_row(conn)
    assert _tick(conn, idle_for=3600) == []  # an hour: not yet
    assert _tick(conn, idle_for=3 * 3600) == ["h1"]
    assert "idle for 2 hours" in store.inbox(conn, "boss")[-1]["body"]


def test_an_open_question_keeps_it_however_long_it_is_idle(conn):
    _sessions(conn)
    _child_row(conn)
    _say(conn, "which file?")
    assert _tick(conn, idle_for=10 * 3600) == []
    _say(conn, "the first one", sender="boss", to="child")
    assert _tick(conn, idle_for=10 * 3600) == ["h1"]


def test_a_kept_session_is_never_ended(conn):
    _sessions(conn)
    _child_row(conn)
    conn.execute("UPDATE conversations SET keep=1 WHERE conversation='child'")
    conn.commit()

    assert _tick(conn, idle_for=50 * 3600) == []


def test_the_idle_hours_can_be_turned_off(monkeypatch, conn):
    from cabildo import config

    monkeypatch.setattr(config, "idle_end_hours", lambda: 0.0)
    _sessions(conn)
    _child_row(conn)

    assert _tick(conn, idle_for=50 * 3600) == []


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True)


def test_only_a_worktree_with_nothing_to_lose_is_removed(tmp_path):
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q")
    _git(main, "commit", "-q", "--allow-empty", "-m", "one")
    tree = tmp_path / "tree"
    _git(main, "worktree", "add", "-q", "--detach", str(tree))

    assert finishing.remove_worktree(str(main), []) == ""
    assert "another session" in finishing.remove_worktree(str(tree), [str(tree)])
    (tree / "new.txt").write_text("x")
    assert "uncommitted" in finishing.remove_worktree(str(tree), [])
    _git(tree, "add", "new.txt")
    _git(tree, "commit", "-q", "-m", "two")
    assert "on no branch" in finishing.remove_worktree(str(tree), [])
    _git(tree, "branch", "keep-it")
    assert "removed" in finishing.remove_worktree(str(tree), [])
    assert not tree.exists()
