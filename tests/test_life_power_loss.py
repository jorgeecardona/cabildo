"""A power loss and the next start of the daemon (LIFE-3).

The rows say that sessions work, and none of their processes exists.
"""

from __future__ import annotations

import subprocess

import pytest

pytest.importorskip("musil")
from cabildo import daemon, life_reports, lifetime_store, store

CONVERSATIONS = ("life3-power-a-91c2", "life3-power-b-91c2")


def _rows_that_say_working(conn) -> None:
    """Two sessions in a turn, with a claim, whose processes the machine lost."""
    children = [subprocess.Popen(["sleep", "60"]) for _ in CONVERSATIONS]
    for conversation, child in zip(CONVERSATIONS, children, strict=True):
        store.register_session(conn, conversation, cwd="/", claude_pid=child.pid)
        lifetime_store.seen(conn, conversation, child.pid)
        lifetime_store.turn(conn, conversation, "prompt")
        store.acquire_claim(
            conn,
            resource=f"file:{conversation}",
            holder_session=conversation,
            holder_handle=None,
            project=None,
            ttl_seconds=600,
            note=None,
        )
    for child in children:
        child.kill()
        child.wait()


def test_the_daemon_start_after_a_power_loss_ends_the_sessions_as_lost(home) -> None:
    conn = store.connect()
    _rows_that_say_working(conn)

    assert daemon.main(["--once", "--no-monitor", "--no-notify"]) == 0

    for conversation in CONVERSATIONS:
        life = lifetime_store.ConversationStore(conn, conversation).load()
        assert (life.state, life.do_not_resume) == ("lost", False)
    assert conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 0

    assert life_reports.report(conn, lambda _s, _b: None) == len(CONVERSATIONS)
    (message,) = conn.execute(
        "SELECT body FROM messages WHERE to_session=?", (store.HUMAN_SESSION,)
    ).fetchall()
    assert message["body"].count("was lost") == len(CONVERSATIONS)
    conn.close()


def test_a_lost_conversation_is_resumed_and_reported_only_once(home, tmp_path) -> None:
    conn = store.connect()
    _rows_that_say_working(conn)
    conversation = CONVERSATIONS[0]
    project = tmp_path / "projects" / "p"
    project.mkdir(parents=True)
    (project / f"{conversation}.jsonl").write_text("{}\n")

    # the workspace may resume before the daemon runs: the resume ends the stale row itself
    lifetime_store.resume(conn, conversation, keep=True, config_dir=str(tmp_path))
    daemon.main(["--once", "--no-monitor", "--no-notify"])

    states = [
        r["state"]
        for r in conn.execute(
            "SELECT state FROM life_sessions WHERE conversation=? ORDER BY id", (conversation,)
        )
    ]
    assert states == ["lost", "starting"]
    life_reports.report(conn, lambda _s, _b: None)
    assert life_reports.report(conn, lambda _s, _b: None) == 0
    conn.close()
