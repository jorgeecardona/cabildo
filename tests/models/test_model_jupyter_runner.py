"""The states of a Jupyter runner, and the code that runs them (LIFE-1)."""

from __future__ import annotations

import os

import pytest

pytest.importorskip("musil")  # Python >=3.12
from musil import check

from cabildo import jupyter, jupyter_model


def test_the_runner_model_holds() -> None:
    result = check(jupyter_model.MODEL)
    assert result.ok, result


@pytest.fixture
def _runner(monkeypatch, tmp_path):
    monkeypatch.setattr(jupyter, "root", lambda: tmp_path)
    monkeypatch.setattr(jupyter, "_is_server", lambda _pid: True)


def _live(paused: bool = False) -> None:
    jupyter.runner_dir("r").mkdir(parents=True, exist_ok=True)
    jupyter._write_state(jupyter.RunnerState("r", os.getpid(), 1, "/", 0.0, paused=paused))


@pytest.mark.usefixtures("_runner")
def test_a_server_that_runs_is_not_started_twice() -> None:
    _live()

    assert not jupyter._transition("r", "start", lambda: pytest.fail("a second server"))


@pytest.mark.usefixtures("_runner")
def test_the_daemon_does_not_start_a_stopped_runner() -> None:
    jupyter.runner_dir("r").mkdir(parents=True)
    (jupyter.runner_dir("r") / "stopped").write_text("")
    done: list[str] = []

    assert not jupyter._transition("r", "autostart", lambda: done.append("autostart"))
    assert jupyter._transition("r", "start", lambda: done.append("start"))
    assert done == ["start"]
