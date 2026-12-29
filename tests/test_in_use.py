"""Opening a folder resumes the sessions that were in use there (SWITCH-20, 21, REL-14)."""

from __future__ import annotations

import os
import subprocess

import pytest

from cabildo import config, host_client, in_use, store, transcript
from tests.conftest import make_session


def _session(tmp_path, sid: str, pid: int = 100, role: str = "") -> in_use.Session:
    return in_use.Session(sid, str(tmp_path), str(tmp_path), role, pid)


def _pending(conn, folder) -> list[str]:
    return [r.session_id for r in in_use.pending(conn, str(folder), runs=lambda _r: False)]


@pytest.fixture
def transcripts(tmp_path, monkeypatch):
    root = tmp_path / "transcripts"
    root.mkdir()
    monkeypatch.setattr(transcript, "transcript_root", lambda: root)
    return root


def test_a_session_that_went_away_is_resumed_from_its_folder_or_a_parent(conn, tmp_path):
    in_use.see(conn, [_session(tmp_path, "a")])

    assert _pending(conn, tmp_path) == ["a"]
    assert _pending(conn, tmp_path.parent) == ["a"]
    assert _pending(conn, tmp_path / "other") == []
    assert in_use.pending(conn, str(tmp_path), runs=lambda _r: True) == []


def test_a_session_ended_on_purpose_is_not_resumed_until_it_runs_again(conn, tmp_path):
    make_session(conn, "a", project=str(tmp_path), claude_pid=100)
    in_use.see(conn, [_session(tmp_path, "a")])

    in_use.forget(conn, "a")
    in_use.see(conn, [_session(tmp_path, "a")])  # its process has not exited yet
    assert _pending(conn, tmp_path) == []

    in_use.see(conn, [_session(tmp_path, "a", pid=200)])  # the person started it again
    assert _pending(conn, tmp_path) == ["a"]


def test_a_session_idle_for_days_leaves_the_list(conn, tmp_path, transcripts):
    folder = transcripts / "project"
    folder.mkdir()
    for sid in ("fresh", "old"):
        (folder / f"{sid}.jsonl").write_text("{}")
    os.utime(folder / "old.jsonl", (0, 0))
    both = [_session(tmp_path, "fresh"), _session(tmp_path, "old", pid=200)]
    in_use.see(conn, both)

    in_use.see(conn, both, stale=in_use.idle)

    assert _pending(conn, tmp_path) == ["fresh"]


def test_a_resumed_session_gets_no_prompt(tmp_path, transcripts):
    (transcripts / "a.jsonl").write_text("{}")
    started = []

    why = in_use.start_resumed(
        "a", str(tmp_path), start=lambda cmd, **kw: started.append((cmd[1:], kw["cwd"]))
    )

    assert why == ""
    assert started == [(["--resume", "a"], str(tmp_path))]


def test_a_session_with_no_transcript_is_not_started(tmp_path, transcripts):
    assert in_use.start_resumed("gone", str(tmp_path)) == "it has no transcript"


def test_a_role_that_a_live_session_holds_is_not_taken_back(conn, tmp_path, monkeypatch):
    for sid, status in (("old", "ended"), ("new", "active")):
        make_session(conn, sid, project=str(tmp_path), project_name="x")
        store.set_role(conn, sid, "pm")
        conn.execute("UPDATE sessions SET status=? WHERE session_id=?", (status, sid))
    conn.commit()
    monkeypatch.setattr(config, "resolve_role", lambda *_a: config.Role("pm", "", max=1))

    assert in_use.drop_full_roles(conn, "old") == ["pm"]
    assert store.held_roles(conn, "old") == frozenset()
    assert store.held_roles(conn, "new") == {"pm"}


def test_the_daemon_lists_only_interactive_claude_processes(conn, tmp_path, monkeypatch):
    for sid, pid in (("a", 100), ("task", 200), ("person", 0)):
        make_session(conn, sid, project=str(tmp_path), claude_pid=pid)
    monkeypatch.setattr(in_use, "_headless", lambda pid: pid == 200)

    assert [s.session_id for s in in_use.running(conn, runs=lambda _pid: True)] == ["a"]


@pytest.mark.parametrize(("code", "scoped"), [(0, True), (1, False)])
def test_the_host_gets_a_scope_of_its_own_when_systemd_has_one(code, scoped):
    prefix = host_client.own_scope(run=lambda *_a, **_k: subprocess.CompletedProcess([], code))

    assert ("--scope" in prefix) is scoped
