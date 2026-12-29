"""mcp_stdio.py: a server starts itself again on newer code, between calls (#76)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from cabildo import mcp_stdio as m
from cabildo import upgrade

# --- the line reader ----------------------------------------------------------------------------


def test_reader_gives_lines_none_on_idle_and_empty_at_end() -> None:
    r, w = os.pipe()
    stdin = m._Stdin(r)
    assert stdin.readline(tick=0.05) is None
    os.write(w, b"one\ntwo\npart")
    assert stdin.readline() == b"one\n"
    assert stdin.readline() == b"two\n"
    assert bytes(stdin.buf) == b"part"  # read from the pipe, not a full line yet
    os.close(w)
    assert stdin.readline() == b"part"
    assert stdin.readline() == b""
    os.close(r)


def test_reader_starts_from_handed_over_bytes() -> None:
    r, w = os.pipe()
    stdin = m._Stdin(r, b"first\nsecond\n")
    assert stdin.readline() == b"first\n"
    assert bytes(stdin.buf) == b"second\n"
    os.close(w)
    os.close(r)


# --- the decision to restart --------------------------------------------------------------------


def _server(answer: bool = True) -> tuple[m.McpServer, list[bytes]]:
    server = m.McpServer("t", restart_when=lambda: answer)
    server._stdin = m._Stdin(os.pipe()[0], b"queued\n")
    sent: list[bytes] = []
    server._restart = sent.append  # type: ignore[method-assign]
    return server, sent


def test_idle_tick_restarts_and_hands_over_nothing_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(m.RESTARTED_VAR, raising=False)
    server, sent = _server()
    lines = iter([None, b""])

    async def read_line() -> bytes | None:
        return next(lines)

    asyncio.run(server.serve(read_line, lambda _data: None))
    assert sent == [b""]


def test_a_line_that_arrives_is_carried_not_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(m.RESTARTED_VAR, raising=False)
    server, sent = _server()
    answered: list[bytes] = []
    lines = iter([b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n', b""])

    async def read_line() -> bytes | None:
        return next(lines)

    asyncio.run(server.serve(read_line, answered.append))
    assert sent == [b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n']
    assert answered == []  # the old process does not answer: the new one does


def test_no_restart_while_a_call_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(m.RESTARTED_VAR, raising=False)
    server, _ = _server()
    server._running[1] = asyncio.new_event_loop().create_future()  # type: ignore[assignment]
    assert server._restart_due() is False


def test_no_restart_when_the_last_one_was_recent(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    monkeypatch.setenv(m.RESTARTED_VAR, str(time.time()))
    server, _ = _server()
    assert server._restart_due() is False


def test_a_failing_check_means_no_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(m.RESTARTED_VAR, raising=False)

    def boom() -> bool:
        raise RuntimeError

    server, _ = _server()
    server.restart_when = boom
    assert server._restart_due() is False


def test_input_too_big_to_hand_over_is_not_restarted(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[str] = []
    monkeypatch.setattr(os, "execve", lambda *a: called.append("exec"))
    server = m.McpServer("t", restart_when=lambda: True)
    server._stdin = m._Stdin(os.pipe()[0], b"x" * (m.MAX_HANDOFF + 1))
    server._restart(b"")
    assert called == []


# --- a real process -----------------------------------------------------------------------------

SERVER = textwrap.dedent(
    """
    import os, sys
    from pathlib import Path
    from cabildo import mcp_stdio as m

    flag = Path(sys.argv[1])
    server = m.McpServer("t", restart_when=flag.exists)

    @server.tool()
    def where() -> dict:
        return {"restarted": m.RESTARTED_VAR in os.environ, "pid": os.getpid()}

    @server.tool()
    def noisy() -> str:
        print("stray output")  # must not reach the client
        return "ok"

    server.run()
    """
)


def _call(i: int, tool: str) -> bytes:
    msg = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool}}
    return json.dumps(msg).encode() + b"\n"


def _result(line: bytes) -> dict[str, Any]:
    content = json.loads(line)["result"]["content"][0]["text"]
    return json.loads(content) if content.startswith("{") else {"text": content}


@pytest.fixture
def proc(tmp_path: Path) -> Any:
    script = tmp_path / "server.py"
    script.write_text(SERVER)
    flag = tmp_path / "flag"
    p = subprocess.Popen(
        [sys.executable, str(script), str(flag)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        # inherited from a restarted cabildo server when a session runs the tests
        env={k: v for k, v in os.environ.items() if k != "CABILDO_MCP_RESTARTED_AT"},
    )
    p.flag = flag  # type: ignore[attr-defined]
    yield p
    p.kill()
    p.wait()
    for stream in (p.stdin, p.stdout, p.stderr):
        if stream:
            stream.close()


def test_process_restarts_with_same_pid_and_answers_pipelined_calls_once(proc: Any) -> None:
    proc.stdin.write(_call(1, "where"))
    proc.stdin.flush()
    first = _result(proc.stdout.readline())
    assert first["restarted"] is False

    proc.flag.write_text("newer code")
    proc.stdin.write(_call(2, "where") + _call(3, "noisy") + _call(4, "where"))
    proc.stdin.flush()
    lines = [proc.stdout.readline() for _ in range(3)]
    ids = [json.loads(line)["id"] for line in lines]
    assert sorted(ids) == [2, 3, 4]  # each answered once, none lost
    by_id = {json.loads(line)["id"]: _result(line) for line in lines}
    assert by_id[2]["restarted"] is True
    assert by_id[2]["pid"] == first["pid"]  # same process id: the client sees no break
    assert by_id[3] == {"text": "ok"}  # stdout still works, and the stray print did not leak

    # The flag is still there, but the loop guard stops a second restart.
    proc.stdin.write(_call(5, "where"))
    proc.stdin.flush()
    assert _result(proc.stdout.readline())["restarted"] is True
    proc.stdin.close()
    assert proc.wait(timeout=10) == 0


# --- the version check --------------------------------------------------------------------------


def test_same_version_is_not_newer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upgrade, "installed_version", lambda: upgrade._loaded)
    assert upgrade.newer_code_installed() is False


def test_newer_version_that_imports_restarts(monkeypatch: pytest.MonkeyPatch) -> None:
    tries: list[str] = []
    monkeypatch.setattr(upgrade, "installed_version", lambda: "9.9.9")
    monkeypatch.setattr(upgrade, "_settled", lambda: True)
    monkeypatch.setattr(upgrade, "_imports", lambda _module: tries.append(_module) or True)
    monkeypatch.setattr(upgrade, "_refused", "")
    monkeypatch.setattr(upgrade, "_passed", "")
    assert upgrade.newer_code_installed() is True
    assert upgrade.newer_code_installed() is True
    assert len(tries) == 1  # the second answer needs no new interpreter


def test_newer_version_that_does_not_import_is_tried_once(monkeypatch: pytest.MonkeyPatch) -> None:
    tries: list[str] = []
    monkeypatch.setattr(upgrade, "installed_version", lambda: "9.9.9")
    monkeypatch.setattr(upgrade, "_settled", lambda: True)
    monkeypatch.setattr(upgrade, "_imports", lambda module: tries.append(module) or False)
    monkeypatch.setattr(upgrade, "_refused", "")
    assert upgrade.newer_code_installed() is False
    assert upgrade.newer_code_installed() is False
    assert len(tries) == 1


def test_an_install_still_writing_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upgrade, "installed_version", lambda: "9.9.9")
    monkeypatch.setattr(upgrade, "_settled", lambda: False)
    monkeypatch.setattr(upgrade, "_refused", "")
    assert upgrade.newer_code_installed() is False


def test_installed_version_reads_the_init_literal() -> None:
    import cabildo

    assert upgrade.installed_version() == cabildo.__version__


def test_restarted_at_reads_proc_environ() -> None:
    environ = b"A=1\0" + m.RESTARTED_VAR.encode() + b"=1700000000.5\0B=2\0"
    assert upgrade.restarted_at(environ) == 1700000000.5
    assert upgrade.restarted_at(b"A=1\0") == 0.0
