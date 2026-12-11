"""``[push].max_gates``: only a few pushes provision and run a gate at once, and at low priority."""

from __future__ import annotations

import threading
import time

import pytest

from cabildo import actions, config


@pytest.fixture(autouse=True)
def _fresh_slots(monkeypatch):
    monkeypatch.setattr(actions, "_gate_slots", None)


def _ctx(log: list[str] | None = None) -> actions.Ctx:
    ctx = actions.Ctx(worker="w")
    if log is not None:
        ctx.log = log.append  # type: ignore[method-assign]
    return ctx


def _global_config(home, text: str) -> None:
    (home / "config.toml").write_text(text)


def test_defaults_are_two_gates_at_niceness_ten(home):
    assert config.push_gates() == 2
    assert config.push_gate_nice() == 10


def test_the_limit_and_niceness_come_from_the_global_file(home):
    _global_config(home, "[push]\nmax_gates = 3\ngate_nice = 5\n")
    assert (config.push_gates(), config.push_gate_nice()) == (3, 5)


@pytest.mark.parametrize("bad", ["0", "-2", '"x"', "true", "1.5"])
def test_a_bad_limit_falls_back_or_is_raised_to_one(home, bad):
    _global_config(home, f"[push]\nmax_gates = {bad}\n")
    assert config.push_gates() in (1, 2)


def test_niceness_is_capped_at_19(home):
    _global_config(home, "[push]\ngate_nice = 40\n")
    assert config.push_gate_nice() == 19


def test_no_more_than_the_limit_hold_a_slot_at_once(home):
    _global_config(home, "[push]\nmax_gates = 2\n")
    holding = peak = 0
    lock = threading.Lock()

    def push() -> None:
        nonlocal holding, peak
        with actions._gate_slot(_ctx()):
            with lock:
                holding += 1
                peak = max(peak, holding)
            time.sleep(0.05)
            with lock:
                holding -= 1

    threads = [threading.Thread(target=push) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak == 2


def test_a_push_that_waits_says_so(home):
    _global_config(home, "[push]\nmax_gates = 1\n")
    log: list[str] = []
    started = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with actions._gate_slot(_ctx()):
            started.set()
            release.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    started.wait(5)
    waiter = threading.Thread(target=lambda: actions._gate_slot(_ctx(log)).__enter__())
    waiter.start()
    time.sleep(0.1)
    release.set()
    t.join()
    waiter.join()
    assert log == ["  waiting for a free gate slot"]


def test_a_failing_push_still_frees_its_slot(home):
    _global_config(home, "[push]\nmax_gates = 1\n")
    with pytest.raises(RuntimeError), actions._gate_slot(_ctx()):
        raise RuntimeError
    with actions._gate_slot(_ctx()):
        pass


def test_a_script_runs_at_the_niceness_asked_for(tmp_path):
    rc, out = actions.run(["sh", "-c", "ps -o ni= -p $$"], str(tmp_path), nice=7)
    base = int(actions.run(["sh", "-c", "ps -o ni= -p $$"], str(tmp_path))[1])
    assert rc == 0
    assert int(out) == min(19, base + 7)
