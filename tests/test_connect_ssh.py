"""CONNECT-1: connect laptops over SSH, with no PIN and no mDNS.

Each "remote" laptop is a daemon subprocess with its own CABILDO_HOME. The SSH command is
replaced by a runner that runs the real ``cabildo machines ...`` of that laptop's home, so
identity, accept and probe run for real; only the SSH transport is faked.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from cabildo import connect, lan, machines, pair, store
from tests.test_pair import _MACHINE_A, _free_port

pytestmark = pytest.mark.skipif(not pair.openssl_available(), reason="needs openssl")

_CLI = "import sys; from cabildo import cli; sys.exit(cli.main(sys.argv[1:]))"


@pytest.fixture(autouse=True)
def _bus_exists(home):
    store.connect().close()


class Remote:
    """A laptop: a daemon with its own home, reached through ``run``."""

    def __init__(self, root: Path, name: str) -> None:
        self.home = root / name
        self.home.mkdir()
        self.port = _free_port()
        (self.home / "config.toml").write_text(f"[lan]\nport = {self.port}\n")
        self.env = {
            **os.environ,
            "CABILDO_HOME": str(self.home),
            "CABILDO_CONFIG": str(self.home / "config.toml"),
        }
        self.proc = subprocess.Popen(
            [sys.executable, "-c", _MACHINE_A],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env=self.env,
        )
        assert self.proc.stdout is not None
        self.node = json.loads(self.proc.stdout.readline())["node"]

    def peers(self) -> dict[str, dict[str, object]]:
        path = self.home / "lan" / "peers.json"
        return {p["node"]: p for p in json.loads(path.read_text())} if path.exists() else {}

    def stop(self) -> None:
        self.proc.kill()
        self.proc.wait()


@pytest.fixture
def laptops(tmp_path):
    made: list[Remote] = []

    def make(name: str) -> Remote:
        r = Remote(tmp_path, name)
        made.append(r)
        return r

    yield make
    for r in made:
        r.stop()


def _runner(by_target: dict[str, Remote]):
    def run(target: str, remote: list[str], stdin: str | None):
        env = by_target[target].env
        return subprocess.run(
            [sys.executable, "-c", _CLI, *remote[1:]],
            input=stdin,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )

    return run


@pytest.fixture
def here(home, monkeypatch):
    """This laptop: its daemon service runs in the test process."""
    port = _free_port()
    monkeypatch.setattr(lan, "lan_settings", lambda: {"port": port})
    svc = lan.start_service(lambda _m: None)
    assert svc is not None
    yield svc
    svc.close()


def test_one_command_connects_three_laptops_to_each_other(here, laptops):
    a, b = laptops("a"), laptops("b")
    done = connect.connect(["a", "b"], run=_runner({"a": a, "b": b}))
    assert done.problems == [], connect.report(done)
    assert len(done.links) == 6  # three laptops, each to the two others
    me = pair.load_identity()
    assert me is not None
    # every laptop holds the other two, with the certificate of each
    assert set(pair.load_peers()) == {a.node, b.node}
    assert set(a.peers()) == {me.node, b.node}
    assert set(b.peers()) == {me.node, a.node}
    # this laptop knows how to reach the others over SSH; they know nothing of each other's SSH
    assert {p.ssh for p in pair.load_peers().values()} == {"a", "b"}
    assert {str(p["ssh"]) for p in a.peers().values()} == {""}
    assert "connected 3 laptops" in connect.report(done)


def test_the_connected_laptops_sync_with_no_pin_and_no_window(here, laptops):
    a = laptops("a")
    connect.connect(["a"], run=_runner({"a": a}))
    here.sync_once()
    st = lan.load_status()[a.node]
    assert st.error == "" and st.at > 0
    # a's record of this laptop is not pending: connect writes both sides, nobody waits
    assert not any(p["pending_since"] for p in a.peers().values())


def test_a_second_run_changes_nothing_that_the_laptops_chose(here, laptops):
    a = laptops("a")
    run = _runner({"a": a})
    connect.connect(["a"], run=run, share=["alpha"])
    first = pair.load_peers()[a.node]
    connect.connect(["a"], run=run)
    again = pair.load_peers()[a.node]
    assert again.paired_at == first.paired_at and again.ssh == "a"
    assert again.share == ["alpha"]  # a run without --share keeps the list


def test_a_closed_port_is_named_at_connect_time(here, laptops, monkeypatch):
    a = laptops("a")
    real = connect._laptop

    def wrong_port(target, info):
        laptop = real(target, info)
        if not target:
            return laptop
        return connect.Laptop(
            laptop.target, laptop.node, laptop.name, laptop.cert, _free_port(), laptop.addresses
        )

    monkeypatch.setattr(connect, "_laptop", wrong_port)
    done = connect.connect(["a"], run=_runner({"a": a}))
    assert done.problems
    text = connect.report(done)
    assert "cannot reach" in text and "--address" in text


def test_the_port_is_read_live_from_the_running_daemon(here):
    assert connect.identity()["port"] == here.port
    lan.service_file().write_text(json.dumps({"pid": 2**22 + 123, "port": 1, "node": "x"}))
    assert lan.live_port() is None  # the file of a daemon that is gone is ignored


def test_without_a_live_daemon_or_a_fixed_port_the_error_says_what_to_do(home, monkeypatch):
    monkeypatch.setattr(lan, "lan_settings", dict)
    with pytest.raises(machines.MachineError, match=r"daemon is not running.*\[lan\] port"):
        connect.identity()


def test_a_fixed_port_is_used_when_the_daemon_is_down(home, monkeypatch):
    monkeypatch.setattr(lan, "lan_settings", lambda: {"port": 4242})
    assert connect.identity()["port"] == 4242


def test_cabildo_missing_from_the_ssh_path_says_how_to_fix_it(here):
    def run(target, remote, stdin):
        return subprocess.CompletedProcess([], 127, "", "bash: cabildo: command not found")

    with pytest.raises(machines.MachineError) as err:
        connect.connect(["work"], run=run)
    text = str(err.value)
    assert "non-interactive SSH shell on work" in text and "~/.profile" in text
    assert "--remote-cmd" in text
    assert pair.load_peers() == {}  # nothing was written


def test_a_failed_ssh_names_the_check_and_the_pin_fallback(here):
    def run(target, remote, stdin):
        return subprocess.CompletedProcess([], 255, "", "work: Permission denied (publickey).")

    with pytest.raises(machines.MachineError) as err:
        connect.connect(["work"], run=run)
    text = str(err.value)
    assert "Permission denied" in text and "BatchMode=yes work true" in text
    assert "cabildo pair" in text


def test_two_laptops_with_one_identity_are_refused_before_anything_is_written(here, laptops):
    a = laptops("a")
    with pytest.raises(machines.MachineError, match="same node id"):
        connect.connect(["a", "copy"], run=_runner({"a": a, "copy": a}))
    assert pair.load_peers() == {} and a.peers() == {}


def test_accept_skips_this_laptop_and_a_bad_certificate(home):
    me = pair.load_identity()
    assert me is not None
    good = {"node": "n1", "host": "10.0.0.1", "port": 1, "cert": me.cert_pem, "name": "x"}
    out = connect.accept(
        [
            good,
            {**good, "node": me.node},
            {**good, "node": "n2", "cert": "not a certificate"},
            {"node": "n3"},
        ]
    )
    assert out == {"saved": ["n1"], "skipped": [me.node, "n2", "n3"]}


def test_probe_names_the_laptop_that_does_not_answer(home):
    me = pair.load_identity()
    assert me is not None
    pair.save_peer(pair.PairedPeer("n1", "127.0.0.1", _free_port(), me.cert_pem, 1.0))
    result = connect.probe()
    assert result["n1"] != "" and "127.0.0.1" in result["n1"]


def test_each_laptop_has_its_own_share_list(home, conn):
    me = pair.load_identity()
    assert me is not None
    for node in ("n1", "n2"):
        pair.save_peer(pair.PairedPeer(node, "h", 1, me.cert_pem, 1.0, name=node))
    pair.update_peer("n1", share=["alpha"])
    peers = pair.load_peers()
    assert lan.peer_share(peers["n1"], ["beta"]) == frozenset({"alpha"})
    assert lan.peer_share(peers["n2"], ["beta"]) == frozenset({"beta"})  # no list: [lan] share
    by_node = {m.node: m for m in machines.list_machines()}
    assert "alpha" in by_node["n1"].projects and "alpha" not in by_node["n2"].projects


def test_the_pull_of_a_laptop_gets_only_the_projects_of_its_own_list(here, conn):
    me = pair.load_identity()
    assert me is not None
    pair.save_peer(pair.PairedPeer("nodeB", "h", 1, me.cert_pem, 1.0, share=["alpha"]))
    store.post_message(
        conn, from_session="s", from_handle=None, body="a", topic="proj:alpha", project="/x/alpha"
    )
    store.post_message(
        conn, from_session="s", from_handle=None, body="b", topic="proj:beta", project="/x/beta"
    )
    peer = pair.load_peers()["nodeB"]
    rows, _ = lan.select_all(conn, 0, set(), "nodeB", here.share(peer))
    assert [r["body"] for r in rows] == ["a"]


def test_cabildo_machines_share_sets_and_resets_the_list(home, capsys):
    from cabildo import cli

    me = pair.load_identity()
    assert me is not None
    pair.save_peer(pair.PairedPeer("n1", "h", 1, me.cert_pem, 1.0, name="work"))
    assert cli.main(["machines", "share", "work", "beta", "alpha"]) == 0
    assert pair.load_peers()["n1"].share == ["alpha", "beta"]
    assert cli.main(["machines", "share", "work", "--default"]) == 0
    assert pair.load_peers()["n1"].share is None
    assert cli.main(["machines", "share", "work", "x", "--default"]) == 1
    assert "not both" in capsys.readouterr().err


def test_the_connect_command_reads_its_arguments(home, monkeypatch, capsys):
    from cabildo import cli

    seen: dict[str, object] = {}

    def fake(targets, **kw):
        seen.update(targets=list(targets), **kw)
        return connect.Connected((), ())

    monkeypatch.setattr(connect, "connect", fake)
    code = cli.main(
        [
            "connect",
            "a",
            "b",
            "--share",
            "alpha,beta",
            "--address",
            "a=10.0.0.9",
            "--remote-cmd",
            "/x/cabildo",
        ]
    )
    assert code == 0 and seen["targets"] == ["a", "b"]
    assert seen["share"] == ["alpha", "beta"] and seen["addresses"] == {"a": "10.0.0.9"}
    assert seen["remote_cmd"] == "/x/cabildo"
