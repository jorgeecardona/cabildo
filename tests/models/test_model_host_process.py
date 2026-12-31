"""The states of a process in the session host, and the host code that runs them (LIFE-1)."""

from __future__ import annotations

import os

import pytest

pytest.importorskip("musil")  # Python >=3.12
from musil import check

from cabildo import host, host_process


def test_the_host_process_model_holds() -> None:
    result = check(host_process.MODEL)
    assert result.ok, result


def _session(entry_id: str, pid: int) -> host._Session:
    record = host.Record(
        id=entry_id, cwd="/", command=("claude",), pid=pid, rows=24, cols=80, started_at=0.0
    )
    return host._Session(record, -1, None)


def test_the_host_keeps_one_terminal_for_a_process(tmp_path) -> None:
    hosted = host.Host(str(tmp_path / "s"))
    first, second = _session("a", os.getpid()), _session("b", os.getpid())

    assert hosted._step(first, "host")
    assert not hosted._step(second, "host")
    assert hosted._step(first, "hang_up")
    assert not hosted._step(second, "host")
    assert hosted._step(first, "exit")
    assert not hosted._step(first, "exit")
    assert hosted._step(second, "host")
