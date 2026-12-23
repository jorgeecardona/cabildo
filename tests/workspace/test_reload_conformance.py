"""Replay the traces of the reload model against the pane code, with ``cat`` for Claude.

The model is ``tests/models/test_model_reload_handoff.py``. ``detach`` is ``ClaudePane.detach``,
``attach`` and ``give_up`` are ``SwitcherApp._remount_handed``, ``quit`` is ``ClaudePane.close``.
The test stands in for what is not cabildo's code: ``exec``, the reader that bittty arms, and
the child that exits.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from musil.conformance import areplay, generate_traces
from tests.models.test_model_reload_handoff import Reload, _model, _real_actions
from tests.workspace.test_attach import spawn_on_pty, wait_for

from cabildo.workspace import app, attach, hosting


def child_state(pid: int) -> str:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return "reaped"
    return "exited" if stat.rsplit(")", 1)[1].split()[0] == "Z" else "alive"


def is_master(fd: int) -> bool:
    try:
        return "ptmx" in os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        return False


class Rig:
    """One pane and its child. ``reaps`` holds the reap threads the code started, not yet run."""

    def __init__(self, reaps: list) -> None:
        master, self.child = spawn_on_pty()
        self.reaps = reaps
        self.reaps.clear()
        self.phase = "hosting"
        self.orig = master
        self.dup: int | None = None
        self.pane: hosting.ClaudePane | None = hosting.ClaudePane(
            hosting.Target(session_ids=(), session_id="", command=("cat",)), "p1"
        )
        self.pane.board.pty = attach.attached_pty(master, 24, 80)
        self.pane.board.process = attach.InheritedProcess(self.child.pid)  # type: ignore[assignment]
        self.pane._process = self.pane.board.process  # what ``Terminal.on_mount`` does

    def state(self) -> Reload:
        fd = self.orig
        child = child_state(self.child.pid)
        watched = False
        with contextlib.suppress(KeyError, ValueError):
            selector = asyncio.get_running_loop()._selector  # type: ignore[attr-defined]
            watched = fd >= 0 and bool(selector.get_key(fd))
        return Reload(
            phase=self.phase,
            child=child,
            orig="open" if is_master(fd) else "closed",
            dup="none" if self.dup is None else "open" if is_master(self.dup) else "closed",
            watched=watched,
            reading=self.pane is not None and self.pane.board.pty is not None and child == "alive",
            written_down=attach.ENV in os.environ,
        )

    def wait_until_dead(self) -> None:
        assert wait_for(lambda: child_state(self.child.pid) != "alive"), "the child did not end"

    def run_reaps(self) -> None:
        while self.reaps:
            self.reaps.pop()()

    def reap_now(self) -> None:
        os.waitpid(self.child.pid, 0)

    async def restore(self, *, can_rebuild: bool) -> None:
        """Run the app's own restore of the panes a reload handed over."""

        async def mount(target: hosting.Target, handed: attach.Handed) -> hosting.ClaudePane:
            if not can_rebuild:
                raise RuntimeError("the pane cannot be built")
            pane = hosting.ClaudePane(target, "p1", handed=handed)
            await pane._adopt()
            pane._process = pane.board.process  # what ``Terminal.on_mount`` does
            pane.board.host.disconnect()  # before it reads: the test arms the reader itself
            pane.repaint_child = lambda: None  # type: ignore[method-assign]
            self.pane = pane
            return pane

        fake = SimpleNamespace(_mount=mount, _show=lambda *_a, **_k: None)
        await app.SwitcherApp._remount_handed(fake)  # type: ignore[arg-type]

    async def apply(self, name: str) -> None:
        loop = asyncio.get_running_loop()
        match name:
            case "arm_reader":
                loop.add_reader(self.orig, lambda: None)
            case "read_completes":
                loop.remove_reader(self.orig)
            case "claude_exits":
                os.kill(self.child.pid, signal.SIGKILL)
                self.wait_until_dead()
            case "detach":
                assert self.pane is not None
                handed = self.pane.detach()
                assert handed is not None
                attach.put([handed])
                self.dup, self.phase = handed.fd, "handed"
            case "exec":
                self.pane, self.phase = None, "restarted"  # the old program is gone
            case "attach":
                await self.restore(can_rebuild=True)
                assert self.pane is not None
                self.orig, self.dup, self.phase = self.pane.board.pty.master_fd, None, "hosting"  # type: ignore[union-attr]
            case "give_up":
                alive = child_state(self.child.pid) == "alive"
                await self.restore(can_rebuild=False)
                if alive:
                    self.wait_until_dead()
                else:
                    self.run_reaps()
                self.phase = "closed"
            case "quit":
                assert self.pane is not None
                alive = child_state(self.child.pid) == "alive"
                self.pane.close()
                if alive:
                    self.wait_until_dead()
                else:  # a reap of an ended child returns at once
                    self.run_reaps()
                self.pane, self.phase = None, "closed"
            case "parent_reaps":
                if self.phase == "hosting":
                    assert self.pane is not None
                    self.pane._check_exit()
                elif self.phase == "closed":
                    self.run_reaps()  # only a reap the code started
                else:  # no program is running: the child is reaped by the next one
                    self.reap_now()
            case _:
                raise AssertionError(f"no code for the action {name}")

    def close(self) -> None:
        self.run_reaps()
        with contextlib.suppress(ProcessLookupError):
            self.child.kill()
        with contextlib.suppress(subprocess.TimeoutExpired, ChildProcessError):
            self.child.wait(timeout=3)
        # A descriptor a file object owns is closed through that object: closing the number
        # leaves the object to close it again later, when another pane may hold the number.
        if self.pane is not None and self.pane.board.pty is not None:
            attach.release(self.pane.board.pty)
        if self.dup is not None and is_master(self.dup):
            attach.discard(self.dup)
        os.environ.pop(attach.ENV, None)


@pytest.fixture
def reaps(monkeypatch) -> list:
    """Hold the reap threads the pane code starts, so the test decides when they run."""
    held: list = []

    def thread(*, target, **_kwargs):
        return SimpleNamespace(start=lambda: held.append(target))

    for module in (hosting, app):
        monkeypatch.setattr(module, "threading", SimpleNamespace(Thread=thread))
    monkeypatch.delenv(attach.ENV, raising=False)
    return held


def test_the_reload_code_conforms_to_its_model(reaps):
    rigs: list[Rig] = []

    async def step(rig: Rig | None, name: str) -> Rig | None:
        if rig is None:
            if rigs:
                rigs.pop().close()
            rig = Rig(reaps)
            rigs.append(rig)
            assert rig.state() == Reload()
        await rig.apply(name)
        return rig

    async def run():
        traces = generate_traces(_model(_real_actions()), cover="edges")
        try:
            return await areplay(
                traces,
                step_fn=step,
                project=lambda rig: Reload() if rig is None else rig.state(),
                start=None,
            )
        finally:
            while rigs:
                rigs.pop().close()

    result = asyncio.run(run())
    assert result.ok, str(result)
