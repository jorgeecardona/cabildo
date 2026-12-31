"""CONNECT-2: list the laptops, see what each receives, revoke one on both sides."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from cabildo import cli, lan, machines, mcp_server, pair, store

# real multicast: one xdist worker for all the files that use it
pytestmark = pytest.mark.xdist_group("network")


@pytest.fixture
def cert(home) -> str:
    me = pair.load_identity()
    if me is None:
        pytest.skip("needs openssl")
    return me.cert_pem


def _peer(cert: str, node: str, name: str, **kw: Any) -> pair.PairedPeer:
    return pair.PairedPeer(node, "10.0.0.5", 4000, cert, 1_766_000_000.0, name=name, **kw)


def test_the_list_shows_host_paired_date_last_sync_error_rooms_and_projects(conn, cert):
    pair.save_peer(_peer(cert, "nodework1", "work-laptop", ssh="work"))
    store.replace_remote_sessions(
        conn, "nodework1", [{"session_id": "ra", "handle": "ana", "project_name": "alpha"}]
    )
    store.ensure_topic(conn, "statsx-room", scope="shared")
    conn.commit()
    lan.save_status(
        {"nodework1": lan.SyncStatus(time.time() - 30, 3, 3, 9, error="unreachable: timed out")}
    )
    [m] = machines.list_machines()
    assert (m.name, m.host, m.port, m.ssh) == ("work-laptop", "10.0.0.5", 4000, "work")
    assert m.error == "unreachable: timed out" and m.last_sync is not None
    assert "statsx-room" in m.rooms and m.projects == ("alpha",)
    text = machines.describe(m)
    for want in (
        "work-laptop",
        "10.0.0.5:4000",
        "paired 2025-12-",
        "FAILED: unreachable: timed out",
        "#statsx-room",
        "projects: alpha",
        "ssh work",
    ):
        assert want in text, text


def test_a_laptop_that_waits_for_its_first_pull_says_so(home, cert):
    pair.save_peer(_peer(cert, "nodenew01", "new", pending_since=time.time()))
    [m] = machines.list_machines()
    assert "waiting for its first pull" in machines.describe(m)


def test_cabildo_machines_prints_the_list_and_json(home, cert, capsys):
    assert cli.main(["machines"]) == 0
    assert "no laptop is connected" in capsys.readouterr().out
    pair.save_peer(_peer(cert, "nodework1", "work-laptop"))
    assert cli.main(["machines"]) == 0
    assert "work-laptop" in capsys.readouterr().out
    assert cli.main(["machines", "--json"]) == 0
    [row] = json.loads(capsys.readouterr().out)
    assert row["node"] == "nodework1" and row["label"] == "work-laptop"


def test_the_peers_tool_names_each_laptop_and_what_it_receives(home, cert):
    pair.save_peer(_peer(cert, "nodework1", "work-laptop"))
    [row] = [r for r in mcp_server.peers() if r.get("node") == "nodework1"]
    assert row["name"] == "work-laptop" and row["paired_at"] > 0
    assert set(row["receives"]) == {"rooms", "projects"}


def test_a_laptop_is_found_by_name_address_or_node_prefix(home, cert):
    pair.save_peer(_peer(cert, "abcd1234", "work-laptop"))
    for token in ("work-laptop", "WORK-LAPTOP", "10.0.0.5", "abcd"):
        assert machines.find(token).node == "abcd1234"
    with pytest.raises(machines.MachineError, match="no paired laptop is called 'nope'"):
        machines.find("nope")
    pair.save_peer(_peer(cert, "abff9999", "other"))
    with pytest.raises(machines.MachineError, match="names 2 laptops"):
        machines.find("10.0.0.5")


def test_revoke_removes_the_record_here_then_there_over_ssh(home, cert):
    me = pair.load_identity()
    assert me is not None
    pair.save_peer(_peer(cert, "abcd1234", "work-laptop", ssh="work"))
    calls: list[tuple[str, list[str]]] = []

    def run(target: str, remote: list[str], stdin: str | None):
        calls.append((target, remote))
        return subprocess.CompletedProcess([], 0, stdout='{"removed": true}\n', stderr="")

    done = machines.revoke("work-laptop", run=run)
    assert pair.load_peers() == {}
    assert calls == [("work", ["cabildo", "machines", "forget", me.node])]
    assert (done.here, done.there) == (True, "removed")
    assert "removed this laptop on work-laptop over SSH" in "\n".join(done.lines())
    assert pair.load_removed()  # a pull of the revoked laptop reads "removed on <host>"


def test_revoke_without_ssh_says_the_next_pull_removes_it(home, cert):
    pair.save_peer(_peer(cert, "abcd1234", "pin-laptop"))
    done = machines.revoke("pin-laptop", run=lambda *_a: pytest.fail("no ssh address"))
    assert (done.here, done.there) == (True, "no ssh")
    assert "next pull is refused" in "\n".join(done.lines())


def test_revoke_takes_an_ssh_address_when_none_is_stored(home, cert):
    pair.save_peer(_peer(cert, "abcd1234", "pin-laptop"))
    seen: list[str] = []

    def run(target: str, remote: list[str], stdin: str | None):
        seen.append(target)
        return subprocess.CompletedProcess([], 0, stdout='{"removed": false}', stderr="")

    done = machines.revoke("pin-laptop", ssh="me@pin", run=run)
    assert seen == ["me@pin"] and done.there == "none"


def test_revoke_that_cannot_reach_the_laptop_still_removes_the_record_here(home, cert):
    pair.save_peer(_peer(cert, "abcd1234", "work-laptop", ssh="work"))

    def run(target: str, remote: list[str], stdin: str | None):
        return subprocess.CompletedProcess([], 255, stdout="", stderr="ssh: connect timed out\n")

    done = machines.revoke("work-laptop", run=run)
    assert pair.load_peers() == {} and done.there == "failed"
    assert "ssh: connect timed out" in "\n".join(done.lines())


def test_revoke_runs_forget_in_the_cabildo_of_the_other_laptop(tmp_path, home, cert):
    """Two homes, the real ``cabildo machines forget`` as the remote command."""
    me = pair.load_identity()
    assert me is not None
    other = tmp_path / "other"
    other.mkdir()
    env = {**os.environ, "CABILDO_HOME": str(other)}
    prog = "import sys; from cabildo import cli; sys.exit(cli.main(sys.argv[1:]))"
    seed = (
        "from cabildo import pair; pair.save_peer(pair.PairedPeer("
        f"{me.node!r}, 'h', 1, {cert!r}, 1.0, name='first'))"
    )
    subprocess.run([sys.executable, "-c", seed], env=env, check=True)
    pair.save_peer(_peer(cert, "abcd1234", "other-laptop", ssh="other"))

    def run(target: str, remote: list[str], stdin: str | None):
        return subprocess.run(
            [sys.executable, "-c", prog, *remote[1:]],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    done = machines.revoke("other-laptop", run=run)
    assert done.there == "removed", done
    assert not json.loads((Path(other) / "lan" / "peers.json").read_text())


# --------------------------------------------------------------------------- #
# [chat] share_general: the docs promise that #general goes to paired laptops.
# --------------------------------------------------------------------------- #
def test_general_is_not_sent_unless_share_general_is_on(conn):
    store.ensure_topic(conn, "general", scope="local")
    store.post_message(conn, from_session="me", from_handle=None, body="hello", topic="general")
    assert lan.select_all(conn, 0, set(), "nodeB")[0] == []
    rows, _ = lan.select_all(conn, 0, set(), "nodeB", general="general")
    assert [r["body"] for r in rows] == ["hello"]


def test_the_service_sends_general_only_when_the_config_says_so(home, monkeypatch):
    from cabildo import config

    me = pair.load_identity()
    if me is None:
        pytest.skip("needs openssl")
    svc = lan.Service(me, 0, lambda _m: None)
    monkeypatch.setattr(config, "share_general", lambda: False)
    assert svc.general() is None
    monkeypatch.setattr(config, "share_general", lambda: True)
    assert svc.general() == "general"
    monkeypatch.setattr(config, "chat_room", lambda: "swarm")
    assert svc.general() == "swarm"


def test_the_list_counts_general_among_the_rooms_when_it_is_shared(conn, cert, monkeypatch):
    from cabildo import config

    pair.save_peer(_peer(cert, "nodework1", "work-laptop"))
    assert "general" not in machines.list_machines()[0].rooms
    monkeypatch.setattr(config, "share_general", lambda: True)
    assert "general" in machines.list_machines()[0].rooms
