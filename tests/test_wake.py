"""Tests for the wake feature: session_has_process, wake_notify, wake action."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from cabildo import actions, store
from cabildo.wake_notify import _notify
from tests.conftest import make_session

# --------------------------------------------------------------------------- #
# store.session_has_process
# --------------------------------------------------------------------------- #


def test_session_has_process_unknown_session(conn) -> None:
    assert store.session_has_process(conn, "no-such-session") is None


def test_session_has_process_remote_session(conn) -> None:
    # Register with client="lan:somenode" to simulate a remote session.
    store.register_session(
        conn,
        "remote-sess",
        cwd="/r/a",
        project="/r/a",
        project_name="a",
        claude_pid=0,
        client="lan:somenode",
    )
    assert store.session_has_process(conn, "remote-sess") is None


def test_session_has_process_dead_pid(conn) -> None:
    make_session(conn, "sess1", claude_pid=0)
    # pid=0 → no process
    assert store.session_has_process(conn, "sess1") is False


def test_session_has_process_alive_pid(conn, monkeypatch: pytest.MonkeyPatch) -> None:
    make_session(conn, "sess2", claude_pid=12345)
    import cabildo.procs as procs_mod

    monkeypatch.setattr(procs_mod, "_alive", lambda _pid: True)
    assert store.session_has_process(conn, "sess2") is True


# --------------------------------------------------------------------------- #
# wake_notify._notify
# --------------------------------------------------------------------------- #


def test_notify_sends_dm_when_inbox_has_no_process(conn, monkeypatch: pytest.MonkeyPatch) -> None:
    import cabildo.procs as procs_mod

    monkeypatch.setattr(procs_mod, "_alive", lambda _pid: False)

    sender = "sender-session"
    target = "target-session"
    make_session(conn, sender, handle="alice", claude_pid=0, project="/r/a", project_name="a")
    make_session(conn, target, handle="bob", claude_pid=0, project="/r/a", project_name="a")

    store.post_message(
        conn,
        from_session=sender,
        from_handle="alice",
        body="hello",
        to_session=target,
        project=None,
        urgent=False,
    )

    _notify(conn)

    # sender should have received a daemon DM
    rows = conn.execute(
        "SELECT body, reply_to, from_session FROM messages WHERE to_session=? AND from_session=?",
        (sender, "daemon"),
    ).fetchall()
    assert len(rows) == 1
    assert "bob" in rows[0]["body"]
    assert "1 message" in rows[0]["body"]


def test_notify_does_not_duplicate(conn, monkeypatch: pytest.MonkeyPatch) -> None:
    import cabildo.procs as procs_mod

    monkeypatch.setattr(procs_mod, "_alive", lambda _pid: False)

    sender = "sender2"
    target = "target2"
    make_session(conn, sender, handle="alice2", claude_pid=0)
    make_session(conn, target, handle="bob2", claude_pid=0)

    store.post_message(
        conn,
        from_session=sender,
        from_handle="alice2",
        body="hi",
        to_session=target,
        project=None,
        urgent=False,
    )

    _notify(conn)
    _notify(conn)  # second call must not send another DM

    rows = conn.execute(
        "SELECT id FROM messages WHERE to_session=? AND from_session=?",
        (sender, "daemon"),
    ).fetchall()
    assert len(rows) == 1


def test_notify_skips_alive_session(conn, monkeypatch: pytest.MonkeyPatch) -> None:
    import cabildo.procs as procs_mod

    monkeypatch.setattr(procs_mod, "_alive", lambda _pid: True)

    sender = "sender3"
    target = "target3"
    make_session(conn, sender, handle="alice3", claude_pid=12345)
    make_session(conn, target, handle="bob3", claude_pid=12345)

    store.post_message(
        conn,
        from_session=sender,
        from_handle="alice3",
        body="ping",
        to_session=target,
        project=None,
        urgent=False,
    )

    _notify(conn)

    count = conn.execute(
        "SELECT count(*) FROM messages WHERE to_session=? AND from_session=?",
        (sender, "daemon"),
    ).fetchone()[0]
    assert count == 0


# --------------------------------------------------------------------------- #
# wake action
# --------------------------------------------------------------------------- #


def _make_ctx() -> actions.Ctx:
    return actions.Ctx(worker="test")


def test_wake_rejects_missing_session_id() -> None:
    with pytest.raises(actions.Reject, match="session_id"):
        actions.wake({}, _make_ctx())


def test_wake_rejects_when_workspace_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("cabildo.roles_keep.workspace_open", lambda: False)
    with pytest.raises(actions.Reject, match="workspace"):
        actions.wake({"session_id": "abc"}, _make_ctx())


def test_wake_rejects_when_session_not_found(
    conn, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("cabildo.roles_keep.workspace_open", lambda: True)
    monkeypatch.setattr("os.getloadavg", lambda: (0.0, 0.0, 0.0))
    with pytest.raises(actions.Reject, match="not found"):
        actions.wake({"session_id": "nosuchsession"}, _make_ctx())


def test_wake_rejects_when_already_running(
    conn, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("cabildo.roles_keep.workspace_open", lambda: True)
    monkeypatch.setattr("os.getloadavg", lambda: (0.0, 0.0, 0.0))
    import cabildo.procs as procs_mod

    monkeypatch.setattr(procs_mod, "resumes", lambda _sid: True)

    make_session(conn, "sess-run", claude_pid=0, project=str(tmp_path), project_name="x")

    result = actions.wake(
        {"session_id": "sess-run", "_from_handle": "alice"},
        _make_ctx(),
    )
    assert result["ok"] is False
    assert "already runs" in result["reason"]


def test_wake_rejects_when_no_transcript(
    conn, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("cabildo.roles_keep.workspace_open", lambda: True)
    monkeypatch.setattr("os.getloadavg", lambda: (0.0, 0.0, 0.0))
    import cabildo.procs as procs_mod

    monkeypatch.setattr(procs_mod, "resumes", lambda _sid: False)
    monkeypatch.setattr("cabildo.transcript.transcript_root", lambda: tmp_path)

    make_session(conn, "sess-no-tx", claude_pid=0, project=str(tmp_path), project_name="x")

    with pytest.raises(actions.Reject, match="transcript"):
        actions.wake(
            {"session_id": "sess-no-tx", "_from_handle": "alice"},
            _make_ctx(),
        )


def test_wake_starts_session(conn, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("cabildo.roles_keep.workspace_open", lambda: True)
    monkeypatch.setattr("os.getloadavg", lambda: (0.0, 0.0, 0.0))
    import cabildo.procs as procs_mod

    monkeypatch.setattr(procs_mod, "resumes", lambda _sid: False)
    monkeypatch.setattr("cabildo.transcript.transcript_root", lambda: tmp_path)
    # Create a fake transcript file
    (tmp_path / "sess-wake.jsonl").write_text("{}\n")

    started: list[Any] = []
    monkeypatch.setattr(
        "cabildo.host_client.start_session",
        lambda cmd, *, cwd, env=None, **_kw: started.append(cmd) or MagicMock(),
    )

    make_session(conn, "sess-wake", claude_pid=0, project=str(tmp_path), project_name="x")

    result = actions.wake(
        {"session_id": "sess-wake", "_from_handle": "alice", "message_id": 42},
        _make_ctx(),
    )
    assert result["ok"] is True
    assert len(started) == 1
    assert "--resume" in started[0]
    assert "sess-wake" in started[0]
