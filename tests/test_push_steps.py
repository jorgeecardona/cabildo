"""Each step of a push says how long it took, and a push that waited for a gate slot says so."""

from __future__ import annotations

import threading
import time

import pytest

from cabildo import actions

from .test_push_verification import identity, push, repo, sh  # noqa: F401 (fixtures)


def _gate(work, body="exit 0"):
    script = work / ".cabildo" / "gate.sh"
    script.parent.mkdir(exist_ok=True)
    script.write_text(f"#!/bin/bash\n{body}\n")
    script.chmod(0o755)
    sh(["git", "add", ".cabildo/gate.sh"], work)
    sh(["git", "commit", "-m", "gate"], work)


def _by_step(res) -> dict:
    return {s["step"]: s for s in res["steps"]}


def test_every_step_of_a_push_has_its_seconds(repo, identity, home):  # noqa: F811
    _origin, work, _sha = repo
    _gate(work, "sleep 0.3")
    steps = _by_step(push(work))
    for name in ("rebase", "gate", "push"):
        assert isinstance(steps[name]["s"], float), name
    assert steps["gate"]["s"] >= 0.3
    assert "gate-wait" not in steps


def test_a_push_that_waited_for_a_slot_records_the_wait(repo, identity, home, monkeypatch):  # noqa: F811
    _origin, work, _sha = repo
    _gate(work)
    (home / "config.toml").write_text("[push]\nmax_gates = 1\n")
    monkeypatch.setattr(actions, "_gate_slots", None)
    started, release = threading.Event(), threading.Event()

    def hold() -> None:
        with actions._gate_slot(actions.Ctx(worker="other")):
            started.set()
            release.wait(60)

    holder = threading.Thread(target=hold)
    holder.start()
    started.wait(5)
    slots = actions._gate_slots
    assert slots is not None  # the holder made it
    acquire = slots.acquire

    def acquire_and_free_later(blocking: bool = True, timeout: float | None = None) -> bool:
        if blocking:  # push() is timing its wait now; a loaded machine reaches here late
            threading.Timer(0.4, release.set).start()
        return acquire(blocking, timeout)

    monkeypatch.setattr(slots, "acquire", acquire_and_free_later)
    steps = _by_step(push(work))
    holder.join()
    assert steps["gate-wait"]["s"] >= 0.3
    assert steps["gate-wait"]["out"] == "waited for a free gate slot"


@pytest.mark.parametrize("seconds", [0.04, 1.26])
def test_since_rounds_to_one_decimal(seconds):
    assert actions._since(time.monotonic() - seconds) == round(seconds, 1)
