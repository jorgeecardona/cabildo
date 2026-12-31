"""The workspace does not resume a conversation that a process already runs (P-6)."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("musil")  # Python >=3.12

from cabildo import host, host_client, lifetime_store, restart
from cabildo.workspace import launch, routing, sessions


@pytest.fixture
def running(conn, monkeypatch):
    """This test process runs the conversation ``abc``."""
    monkeypatch.setattr(restart, "_alive", lambda _pid: True)
    lifetime_store.seen(conn, "abc", os.getpid())
    monkeypatch.setattr(sessions, "project_dirs", lambda _here: [Path("/p")])
    head = SimpleNamespace(session_id="abc", path=Path("/p/abc.jsonl"))
    return SimpleNamespace(
        resumable=head, head=head, chain=[head], ids=("abc",), meta=SimpleNamespace(group="")
    )


def _route(row, records: list[host.Record]):
    return routing.route(row, "/w", None, True, lambda: records, launch.load(), "claude")


def test_a_conversation_that_runs_in_another_terminal_is_not_resumed(running):
    with pytest.raises(host_client.Refused, match=str(os.getpid())):
        _route(running, [])


def test_a_conversation_that_a_hosted_process_runs_is_shown(running):
    record = host.Record(
        id="h1", cwd="/w", command=(), pid=os.getpid(), rows=24, cols=80, started_at=0.0
    )

    found = _route(running, [record])

    assert found is not None
    assert (found.kind, found.host) == ("hosted", record)
