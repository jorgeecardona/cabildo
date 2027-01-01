"""SWITCH-23: every way out of the workspace leaves the terminal as it was before.

Each test runs the real ``cabildo workspace`` on a pseudo terminal, leaves it one way, and reads
what it wrote: the alternate screen, the cursor and the keyboard and paste modes it turned on
must each be turned off again, and the alternate screen left once.
"""

from __future__ import annotations

import fcntl
import os
import pty
import select
import signal
import struct
import sys
import termios
import time
from pathlib import Path

import pytest

SRC = str(Path(__file__).resolve().parents[2] / "src")
ENTER_ALT = b"\x1b[?1049h"
LEAVE_ALT = b"\x1b[?1049l"
# modes the app turns on, paired with the sequence that turns each off
RESTORES = (b"\x1b[?25h", b"\x1b[?2004l", b"\x1b[?1004l", b"\x1b[<u", LEAVE_ALT)


class Run:
    """A workspace on a pseudo terminal."""

    def __init__(self, home: Path, code: str | None = None) -> None:
        self.out = b""
        pid, self.fd = pty.fork()
        if pid == 0:  # pragma: no cover - the child
            env = {
                "HOME": str(home),
                "TERM": "xterm-256color",
                "PATH": os.environ["PATH"],
                "PYTHONPATH": SRC,
                "XDG_CONFIG_HOME": str(home / "config"),
                "XDG_DATA_HOME": str(home / "data"),
                "XDG_STATE_HOME": str(home / "state"),
                "CABILDO_HOME": str(home / "cabildo"),
            }
            argv = [sys.executable, "-m", "cabildo.workspace.app", str(home)]
            if code:
                argv = [sys.executable, "-c", code, str(home)]
            os.execve(sys.executable, argv, env)  # noqa: S606
        self.pid = pid
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))

    def read_until(self, marker: bytes, timeout: float = 30) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if marker in self.out:
                return True
            ready, _, _ = select.select([self.fd], [], [], 0.2)
            if ready:
                try:
                    data = os.read(self.fd, 65536)
                except OSError:
                    return marker in self.out
                if not data:
                    return marker in self.out
                self.out += data
        return marker in self.out

    def drain(self, timeout: float = 20) -> int:
        """Read to the end of the output and return the exit status."""
        self.read_until(b"\0never", timeout)
        for _ in range(50):
            done, status = os.waitpid(self.pid, os.WNOHANG)
            if done:
                return status
            time.sleep(0.1)
        pytest.fail("the workspace did not exit")

    def kill(self) -> None:
        try:
            os.kill(self.pid, signal.SIGKILL)
            os.waitpid(self.pid, 0)
        except (ProcessLookupError, ChildProcessError):
            pass
        os.close(self.fd)


def assert_restored(out: bytes) -> None:
    start = out.find(ENTER_ALT)
    assert start >= 0, "the app never entered the alternate screen"
    tail = out[start:]
    for seq in RESTORES:
        assert seq in tail, f"not turned off: {seq!r}"
    assert tail.count(LEAVE_ALT) == 1
    assert tail.rfind(LEAVE_ALT) > tail.rfind(ENTER_ALT)


@pytest.fixture
def run(tmp_path: Path):
    runs: list[Run] = []

    def start(code: str | None = None) -> Run:
        r = Run(tmp_path, code)
        runs.append(r)
        assert r.read_until(ENTER_ALT), r.out[-300:]
        assert r.read_until(b"this one"), "the list never drew"
        return r

    yield start
    for r in runs:
        r.kill()


def test_quit_key_restores_the_terminal(run) -> None:
    r = run()
    os.write(r.fd, b"q")
    r.drain()
    assert_restored(r.out)


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
def test_signal_restores_the_terminal(run, sig: signal.Signals) -> None:
    r = run()
    os.kill(r.pid, sig)
    status = r.drain()
    assert_restored(r.out)
    assert os.WIFEXITED(status) or os.WIFSIGNALED(status)


def test_crash_restores_the_terminal(run) -> None:
    r = run(
        "import sys\n"
        "from cabildo.workspace import app\n"
        "mount = app.SwitcherApp.on_mount\n"
        "def boom() -> None:\n"
        "    raise RuntimeError('boom')\n"
        "def on_mount(self) -> None:\n"
        "    mount(self)\n"
        "    self.set_timer(1, boom)\n"
        "app.SwitcherApp.on_mount = on_mount\n"
        "sys.exit(app.main([sys.argv[1]]))\n"
    )
    r.drain()
    assert_restored(r.out)
