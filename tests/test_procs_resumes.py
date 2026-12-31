"""procs.resumes: a conversation that a process runs is found before its session registers."""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Iterator

import pytest

from cabildo import procs


@pytest.fixture
def sleeper() -> Iterator[subprocess.Popen[bytes]]:
    code = "import time; time.sleep(60)"
    proc = subprocess.Popen(
        [sys.executable, "-c", code, "--resume", "11111111-2222-3333-4444-555555555555"]
    )
    # Popen returns at the exec, a moment before /proc shows the new command line
    deadline = time.monotonic() + 10
    while "--resume" not in procs.cmdline(proc.pid) and time.monotonic() < deadline:
        time.sleep(0.01)
    yield proc
    proc.kill()
    proc.wait()


def test_a_process_that_runs_resume_with_the_id_is_found(sleeper: subprocess.Popen[bytes]) -> None:
    assert procs.resumes("11111111-2222-3333-4444-555555555555")


def test_another_id_an_empty_id_or_no_process_is_not_found(
    sleeper: subprocess.Popen[bytes],
) -> None:
    assert not procs.resumes("99999999-2222-3333-4444-555555555555")
    assert not procs.resumes("")
