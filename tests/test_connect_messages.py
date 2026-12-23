"""CONNECT-3: a failed connection says why, in words the operator can act on.

Machine A is a subprocess with its own CABILDO_HOME (see ``test_pair``); this process is B.
Both talk over loopback TLS, so the messages are the ones the wire carries.
"""

from __future__ import annotations

import dataclasses
import re
import subprocess
import time
from pathlib import Path

import pytest

from cabildo import lan, mcp_server, pair, store
from tests.test_pair import _ask, _free_port, machine_a  # noqa: F401

pytestmark = pytest.mark.skipif(not pair.openssl_available(), reason="needs openssl")

_STAMP = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")


@pytest.fixture(autouse=True)
def _bus_exists(home):
    store.connect().close()


@pytest.fixture
def stranger(tmp_path: Path) -> pair.Identity:
    """A second laptop: another node id and certificate."""
    d = tmp_path / "stranger"
    d.mkdir()
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=cabildo-other",
            "-keyout",
            str(d / "k"),
            "-out",
            str(d / "c"),
        ],
        capture_output=True,
        check=True,
    )
    return pair.Identity("other-node", d / "c", d / "k", (d / "c").read_text())


def test_a_pin_already_used_says_by_which_laptop_and_when(home, machine_a, stranger):  # noqa: F811
    _, port, hello = machine_a
    me = pair.load_identity()
    assert me is not None
    pair.join(me, "127.0.0.1", port, hello["pin"], _free_port())
    with pytest.raises(pair.PairError) as err:
        pair.join(stranger, "127.0.0.1", port, hello["pin"], _free_port())
    text = str(err.value)
    assert "already used by" in text and pair.host_name() in text
    assert _STAMP.search(text), text
    assert "cabildo pair" in text  # what to do next
    assert list(pair.load_peers()) == [hello["node"]]


def test_a_new_window_still_names_who_used_the_old_pin(home, machine_a, stranger):  # noqa: F811
    proc, port, hello = machine_a
    me = pair.load_identity()
    assert me is not None
    pair.join(me, "127.0.0.1", port, hello["pin"], _free_port())
    window = _ask(proc, {"op": "window"})
    assert window is not None
    fresh = window["pin"]
    with pytest.raises(pair.PairError, match="already used by"):
        pair.join(stranger, "127.0.0.1", port, hello["pin"], _free_port())
    # the typo of a laptop that never had that PIN is still a typo, and the window is open
    pair.join(stranger, "127.0.0.1", port, fresh, _free_port())


def test_two_joiners_on_one_pin_save_one_peer():
    p = pair.Pairing()
    w = p.open()
    assert p.consume(w, "node-1", "laptop-1") is None
    late = p.consume(w, "node-2", "laptop-2")
    assert late is not None and (late.reason, late.node) == ("used", "node-1")
    assert "laptop-1" in late.message


def test_each_way_a_window_ends_has_its_own_message():
    p = pair.Pairing()
    assert p.last_closed() is None
    w = p.open(now=time.time() - pair.PAIR_WINDOW - 1)
    assert p.live() is None
    last = p.last_closed()
    assert last is not None and last.pin == w.pin and "closed at" in last.message
    w = p.open()
    for _ in range(pair.MAX_TRIES):
        p.fail(w)
    last = p.last_closed()
    assert last is not None and "too many wrong PINs" in last.message
    p.open()
    p.open()
    last = p.last_closed()
    assert last is not None and "replaced by a newer one" in last.message


def test_an_unopened_window_says_how_to_open_one(home, machine_a, stranger):  # noqa: F811
    proc, port, _ = machine_a
    # a fresh daemon that never opened a window: its answer names the command
    import json
    import os
    import subprocess as sp
    import sys

    env = {**os.environ, "CABILDO_HOME": str(home) + "-none"}
    Path(env["CABILDO_HOME"]).mkdir()
    code = (
        "import json,sys\nfrom cabildo import lan, store, pair\nstore.connect().close()\n"
        "svc = lan.start_service(lambda m: None)\n"
        "print(json.dumps({'port': svc.port}), flush=True)\nsys.stdin.readline()\n"
    )
    child = sp.Popen(
        [sys.executable, "-c", code], stdin=sp.PIPE, stdout=sp.PIPE, text=True, env=env
    )
    try:
        assert child.stdout is not None
        quiet_port = json.loads(child.stdout.readline())["port"]
        with pytest.raises(pair.PairError, match=r"no pairing window is open.*cabildo pair"):
            pair.join(stranger, "127.0.0.1", quiet_port, "123456", _free_port())
    finally:
        child.kill()
        child.wait()


@pytest.mark.parametrize("reset", [False, True], ids=["tls-alert", "connection-reset"])
def test_not_paired_says_the_laptop_was_removed_on_the_host(home, machine_a, monkeypatch, reset):  # noqa: F811
    proc, port, hello = machine_a
    my_port = _free_port()
    monkeypatch.setattr(lan, "lan_settings", lambda: {"port": my_port})
    svc = lan.start_service(lambda _m: None)
    assert svc is not None
    try:
        pair.join(svc.me, "127.0.0.1", port, hello["pin"], my_port)
        svc.sync_once()
        assert lan.load_status()[hello["node"]].error == ""
        _ask(proc, {"op": "remove", "node": svc.me.node})
        if reset:
            connect = pair.connect

            def reset_a_pinned_connection(me, host, port, peer):
                if peer is not None:
                    raise ConnectionResetError(104, "Connection reset by peer")
                return connect(me, host, port, peer)

            monkeypatch.setattr(pair, "connect", reset_a_pinned_connection)
        svc.sync_once()
        err = lan.load_status()[hello["node"]].error
        assert "removed on" in err and "at " in err and _STAMP.search(err), err
        assert "cabildo connect" in err
    finally:
        svc.close()


def test_a_laptop_never_paired_is_told_there_is_no_record(home):
    assert "no record of this laptop" in pair.refusal("0" * 64)


def test_removing_a_peer_keeps_the_other_records(home):
    me = pair.load_identity()
    assert me is not None
    a = pair.PairedPeer("na", "10.0.0.1", 1, me.cert_pem, 1.0, name="laptop-a")
    pair.save_peer(a)
    assert pair.remove_peer("nope") is None
    assert pair.remove_peer("na") == a
    assert pair.load_peers() == {}
    gone = pair.load_removed()[a.fingerprint]
    assert gone.by == pair.host_name() and "removed on" in pair.refusal(a.fingerprint)
    pair.save_peer(a)  # paired again
    assert pair.load_removed() == {}


def test_the_pair_result_does_not_claim_general_on_both_machines(conn):
    from cabildo import actions

    store.ensure_topic(conn, store.DEFAULT_TOPIC, scope="local")
    conn.commit()
    off = actions._what_is_shared()
    assert "#general stays on each laptop" in off and "both machines" not in off
    store.set_topic_scope(conn, store.DEFAULT_TOPIC, "shared")
    assert "#general is shared" in actions._what_is_shared()


def _remote_agent(conn, node: str) -> None:
    store.replace_remote_sessions(
        conn, node, [{"session_id": "ra", "handle": "ana", "project_name": "alpha"}]
    )


def test_a_dm_to_an_agent_of_another_laptop_says_where_it_lives_and_the_last_sync(home):
    me = pair.load_identity()
    assert me is not None
    pair.save_peer(pair.PairedPeer("nodeB", "10.0.0.9", 1, me.cert_pem, 1.0, name="work-laptop"))
    lan.save_status({"nodeB": lan.SyncStatus(time.time() - 30, 3, 3, 9)})
    conn = store.connect()
    try:
        _remote_agent(conn, "nodeB")
        text = mcp_server._remote_warning(conn, "ra", "ana")
        assert text is not None
        assert "@ana lives on work-laptop" in text and "last sync 3" in text
        lan.save_status({"nodeB": lan.SyncStatus(time.time(), 0, 0, 9, "unreachable: timed out")})
        failed = mcp_server._remote_warning(conn, "ra", "ana")
        assert failed is not None and "failed: unreachable: timed out" in failed
        assert mcp_server._remote_warning(conn, "nobody", None) is None
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Pairing that ends with both laptops or neither (the fixed model of
# tests/models/test_connect_model.py), and a peers file that holds across processes.
# --------------------------------------------------------------------------- #
def test_a_pairing_is_pending_on_a_until_the_first_pull_of_b(home, machine_a, monkeypatch):  # noqa: F811
    proc, port, hello = machine_a
    my_port = _free_port()
    monkeypatch.setattr(lan, "lan_settings", lambda: {"port": my_port})
    svc = lan.start_service(lambda _m: None)
    assert svc is not None
    try:
        pair.join(svc.me, "127.0.0.1", port, hello["pin"], my_port)
        # B saved A at once; A's record of B waits for B's pull.
        assert _wait_for(lambda: _ask(proc, {"op": "peers"}) == {svc.me.node: True})
        svc.sync_once()  # B's first pull
        assert _ask(proc, {"op": "peers"}) == {svc.me.node: False}
    finally:
        svc.close()


def _wait_for(fn, timeout: float = 10.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.1)
    return False


def test_a_pending_record_that_is_never_confirmed_expires(home):
    me = pair.load_identity()
    assert me is not None
    now = time.time()
    pending = pair.PairedPeer("nb", "10.0.0.2", 1, me.cert_pem, now, pending_since=now)
    kept = pair.PairedPeer("nc", "10.0.0.3", 1, me.cert_pem, now)
    pair.save_peer(pending)
    pair.save_peer(kept)
    assert pair.expire_pending(now + pair.PENDING_TTL - 1) == []
    assert pair.expire_pending(now + pair.PENDING_TTL) == ["nb"]
    assert list(pair.load_peers()) == ["nc"]
    assert pair.load_removed() == {}  # it was never a pairing, so nobody was "removed"


def test_the_first_pull_confirms_a_pending_record(home):
    me = pair.load_identity()
    assert me is not None
    pair.save_peer(pair.PairedPeer("nb", "h", 1, me.cert_pem, 1.0, pending_since=5.0))
    assert pair.confirm_peer("nb") and not pair.load_peers()["nb"].pending
    assert not pair.confirm_peer("nobody")


def test_a_stale_writer_cannot_bring_a_removed_laptop_back(home):
    me = pair.load_identity()
    assert me is not None
    peer = pair.PairedPeer("nb", "10.0.0.2", 1, me.cert_pem, 1.0)
    pair.save_peer(peer)
    pair.remove_peer("nb")
    assert pair.update_peer("nb", host="10.0.0.9") is None  # an mDNS address update
    assert pair.load_peers() == {}


_SAVER = """
import sys, time
from cabildo import pair
me = pair.load_identity()
start = float(sys.argv[1])
while time.time() < start:
    pass
for i in range(6):
    pair.save_peer(pair.PairedPeer(f"{sys.argv[2]}-{i}", "h", 1, me.cert_pem, 1.0))
"""


def test_peers_json_is_not_lost_to_concurrent_savers_in_other_processes(home):
    import os
    import sys

    pair.load_identity()
    start = time.time() + 1.5
    procs = [
        subprocess.Popen([sys.executable, "-c", _SAVER, str(start), f"p{k}"], env=dict(os.environ))
        for k in range(4)
    ]
    assert all(p.wait(timeout=60) == 0 for p in procs)
    assert len(pair.load_peers()) == 24


def test_a_refusal_removes_the_record_only_when_it_is_not_new(home, machine_a, monkeypatch):  # noqa: F811
    proc, port, hello = machine_a
    my_port = _free_port()
    monkeypatch.setattr(lan, "lan_settings", lambda: {"port": my_port})
    svc = lan.start_service(lambda _m: None)
    assert svc is not None
    try:
        pair.join(svc.me, "127.0.0.1", port, hello["pin"], my_port)
        _ask(proc, {"op": "remove", "node": svc.me.node})
        svc.sync_once()  # refused, but the record is seconds old: the other side may be writing
        assert hello["node"] in pair.load_peers()
        pair.update_peer(hello["node"], paired_at=time.time() - lan.DROP_GRACE - 1)
        svc.sync_once()  # refused again, now for good: both laptops end with neither
        assert pair.load_peers() == {}
    finally:
        svc.close()


def test_a_pending_record_saved_again_before_it_expires_is_kept(home, monkeypatch):
    me = pair.load_identity()
    assert me is not None
    now = time.time()
    old = pair.PairedPeer("nb", "h", 1, me.cert_pem, 1.0, pending_since=now - 10_000)
    pair.save_peer(old)
    listed = pair.load_peers()

    def paired_again_in_between():
        monkeypatch.setattr(pair, "load_peers", real)
        pair.save_peer(dataclasses.replace(old, pending_since=now))
        return listed

    real = pair.load_peers
    monkeypatch.setattr(pair, "load_peers", paired_again_in_between)
    assert pair.expire_pending(now) == []
    assert pair.load_peers()["nb"].pending_since == now
