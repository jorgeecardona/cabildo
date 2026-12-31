"""Two real Claude processes on one conversation: the exit of one ends nothing of the other."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from cabildo import lifetime_store, store

ID = "77777777-2222-3333-4444-555555555555"
# A process that ``resolve_claude_pid`` takes as a Claude: it runs each hook it is sent.
CLAUDE = """
import subprocess, sys
for line in sys.stdin:
    hook, event = line.rstrip("\\n").split(" ", 1)
    done = subprocess.run(
        [sys.executable, "-c", f"from cabildo.hooks import {hook} as h; h.main()"],
        input=event, capture_output=True, text=True,
    )
    print(done.stdout.replace("\\n", " "), flush=True)
"""

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")


@pytest.fixture
def claude(home):
    script = home / "claude"
    script.write_text(CLAUDE)
    env = {k: v for k, v in os.environ.items() if k not in ("CABILDO_TAG", "CABILDO_ROLE")}
    # a fake notify-send: the test shows nothing and reads what the person was told
    (home / "bin").mkdir()
    fake = home / "bin" / "notify-send"
    fake.write_text(f'#!/bin/sh\necho "$@" >> "{home}/notified"\n')
    fake.chmod(0o755)
    env["PATH"] = f"{home / 'bin'}{os.pathsep}{env['PATH']}"
    env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/nonexistent"
    started = []

    def start():
        proc = subprocess.Popen(
            [sys.executable, str(script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env=env,
        )
        started.append(proc)

        def hook(name, **event):
            assert proc.stdin and proc.stdout
            proc.stdin.write(
                f"{name} {json.dumps({'session_id': ID, 'cwd': str(home), **event})}\n"
            )
            proc.stdin.flush()
            return proc.stdout.readline()

        return proc, hook

    yield start
    for proc in started:
        proc.kill()
        proc.wait()


def _state(conn):
    life = conn.execute("SELECT ended_at, pid FROM life_sessions").fetchall()
    claims = conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0]
    bus = store.get_session(conn, ID)
    assert bus is not None
    return [tuple(r) for r in life], claims, bus["status"], bus["claude_pid"]


@pytest.mark.parametrize("leaves", [0, 1])
def test_one_exit_keeps_the_session_and_claims_of_the_other(claude, home, leaves):
    procs = [claude(), claude()]
    conn = store.connect()
    procs[0][1]("session_start", source="startup")
    store.acquire_claim(
        conn,
        resource="file:x",
        holder_session=ID,
        holder_handle=None,
        project=None,
        ttl_seconds=600,
        note=None,
    )
    assert "also runs in process" in procs[1][1]("session_start", source="resume")
    assert "also runs in process" in procs[0][1]("prompt_submit")
    assert "also runs in process" not in procs[0][1]("prompt_submit")
    assert "two processes on one conversation" in (home / "notified").read_text()

    # the MCP server and the guard of each process find the conversation
    assert [store.session_for_pid(conn, p[0].pid) for p in procs] == [ID, ID]

    gone, stays = procs[leaves], procs[1 - leaves]
    gone[1]("session_end", reason="prompt_input_exit")

    life, claims, status, pid = _state(conn)
    assert life == [(None, stays[0].pid)]
    assert (claims, status, pid) == (1, "active", stays[0].pid)
    assert not lifetime_store.do_not_resume(conn, ID)

    stays[1]("session_end", reason="prompt_input_exit")
    life, claims, status, _ = _state(conn)
    assert life[0][0] is not None
    assert (claims, status) == (0, "ended")
    conn.close()


def test_a_killed_process_does_not_free_the_claim_of_the_other(claude):
    first, second = claude(), claude()
    conn = store.connect()
    first[1]("session_start", source="startup")
    second[1]("session_start", source="resume")
    store.acquire_claim(
        conn,
        resource="file:x",
        holder_session=ID,
        holder_handle=None,
        project=None,
        ttl_seconds=600,
        note=None,
    )
    second[0].kill()  # no SessionEnd
    second[0].wait()

    store.reap_dead_sessions(conn)

    life, claims, status, pid = _state(conn)
    assert life == [(None, first[0].pid)]
    assert (claims, status, pid) == (1, "active", first[0].pid)
    conn.close()


def test_a_reused_pid_is_not_the_recorded_process(home):
    conn = store.connect()
    lifetime_store.seen(conn, ID, os.getpid())
    assert lifetime_store.processes(conn, ID) == [os.getpid()]
    conn.execute("UPDATE life_processes SET start='another boot:1'")
    assert lifetime_store.processes(conn, ID) == []
    conn.close()
