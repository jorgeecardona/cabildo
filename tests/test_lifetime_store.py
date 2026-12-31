"""The writers of a lifetime: the host, the kept roles and the wake go through the model."""

from __future__ import annotations

import ast
import os
import re
import sys
from pathlib import Path

import pytest
from musil.machine import Refused

from cabildo import host, in_use, lifetime_store, procs, store

SRC = Path(lifetime_store.__file__).parent
ID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def transcript(home, monkeypatch):
    """A transcript for ``ID``; no process of this machine resumes it."""
    folder = home / "claude" / "projects" / "p"
    folder.mkdir(parents=True)
    (folder / f"{ID}.jsonl").write_text("{}\n")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "claude"))
    monkeypatch.setattr(procs, "resumes", lambda _sid: False)


@pytest.fixture
def conn(home):
    c = store.connect()
    yield c
    c.close()


def _rows(conn):
    return conn.execute("SELECT state, ended_at FROM life_sessions ORDER BY id").fetchall()


def test_a_second_resume_is_refused(conn, transcript):
    lifetime_store.resume(conn, ID)
    with pytest.raises(Refused, match="already has a session"):
        lifetime_store.resume(conn, ID)
    assert len(_rows(conn)) == 1


def test_a_resume_without_a_transcript_is_refused(conn, transcript):
    with pytest.raises(Refused):
        lifetime_store.resume(conn, "no-transcript")
    assert not _rows(conn)


def test_a_session_whose_process_is_gone_ends_before_the_next_resume(conn, transcript, monkeypatch):
    lifetime_store.resume(conn, ID)
    lifetime_store.set_pid(conn, ID, 999999)
    monkeypatch.setattr(lifetime_store, "_claude", lambda _pid: False)
    lifetime_store.resume(conn, ID)
    assert [r["ended_at"] is None for r in _rows(conn)] == [False, True]


def test_two_open_sessions_of_one_conversation_do_not_fit_the_index(conn, transcript):
    lifetime_store.resume(conn, ID)
    with pytest.raises(store.sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO life_sessions (conversation, state, started_at) VALUES (?,'idle',0)", (ID,)
        )


def test_cabildo_does_not_resume_a_conversation_that_a_person_ended(conn, transcript):
    in_use.forget(conn, ID)
    with pytest.raises(Refused):
        lifetime_store.resume(conn, ID, keep=True)
    lifetime_store.resume(conn, ID)  # a person asks, which lifts it
    assert not lifetime_store.do_not_resume(conn, ID)


def test_a_hook_opens_the_session_of_a_new_conversation(conn, transcript):
    lifetime_store.seen(conn, "new-one", os.getpid())
    lifetime_store.seen(conn, "new-one", os.getpid())
    assert [r["state"] for r in _rows(conn)] == ["starting"]
    lifetime_store.exited(conn, "new-one", os.getpid())
    assert _rows(conn)[0]["ended_at"] is not None


def test_the_host_refuses_a_second_resume_and_ends_the_session_on_exit(conn, transcript, home):
    server = host.Host(str(home / "h.sock"))
    command = (sys.executable, "-c", "import time; time.sleep(30)", "--resume", ID)
    record = server.start({"command": command, "cwd": str(home), "env": dict(os.environ)})
    try:
        lifetime_store.set_pid(conn, ID, 0)  # a fake command is not a Claude: keep it as starting
        with pytest.raises(host.HostError, match=r"^refused: "):
            server.start({"command": command, "cwd": str(home), "env": dict(os.environ)})
    finally:
        session = server.sessions[record.id]
        assert session.proc is not None
        session.proc.kill()
        assert session.ended.wait(10)
    for _ in range(100):
        if _rows(conn)[0]["ended_at"] is not None:
            break
        import time

        time.sleep(0.05)
    assert _rows(conn)[0]["ended_at"] is not None


def test_no_other_module_writes_the_lifetime_tables():
    write = re.compile(
        r"(INSERT\s+(OR\s+\w+\s+)?INTO|UPDATE|DELETE\s+FROM|REPLACE\s+INTO)\s+"
        r"(life_sessions|conversations)\b",
        re.IGNORECASE,
    )
    found = set()
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if write.search(node.value):
                    found.add(path.relative_to(SRC).as_posix())
    assert found == {"lifetime_store.py"}
