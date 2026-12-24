"""CONNECT-6, D-5: a claim held on another laptop is shown with a warning, and never blocks."""

from __future__ import annotations

import time

from cabildo import lan, pair, store
from cabildo import mcp_server as srv
from tests.test_mcp_tools import two_projects  # noqa: F401
from tests.test_pair import _ask, _free_port, machine_a  # noqa: F401


def _claim(conn, session: str = "me", project: str = "/b/alpha", resource: str = "push:alpha"):
    return store.acquire_claim(
        conn,
        resource=resource,
        holder_session=session,
        holder_handle=None,
        project=project,
        ttl_seconds=600,
        note=None,
    )


def _row(**kw):
    return {
        "project_key": "alpha",
        "resource": "push:alpha",
        "holder": "@ana",
        "note": "pushing",
        "expires_in": 100,
    } | kw


def test_a_claim_held_on_another_laptop_is_taken_with_a_warning(conn):
    store.replace_remote_claims(conn, "nodeA", "work", [_row()])
    got = _claim(conn)
    assert got["ok"] is True
    assert got["held_elsewhere"][0]["laptop"] == "work"
    assert got["held_elsewhere"][0]["holder"] == "@ana"
    assert "push:alpha is also held: @ana on work" in got["warning"]


def test_a_remote_claim_is_never_written_into_the_claims_table(conn):
    store.replace_remote_claims(conn, "nodeA", "work", [_row()])
    assert conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 0
    assert store.list_claims(conn) == []
    assert store.file_claim_holders(conn, None, ["a.py"]) == []


def test_another_project_or_resource_gives_no_warning(conn):
    store.replace_remote_claims(conn, "nodeA", "work", [_row()])
    assert "warning" not in _claim(conn, project="/b/beta")
    assert "warning" not in _claim(conn, resource="push:other")


def test_a_remote_claim_runs_out_by_the_clock_of_this_laptop(conn):
    store.replace_remote_claims(conn, "nodeA", "work", [_row(expires_in=0.05)])
    assert store.list_remote_claims(conn)
    time.sleep(0.1)
    assert store.list_remote_claims(conn) == []
    assert "warning" not in _claim(conn)


def test_a_pull_replaces_the_claims_of_that_laptop_only(conn):
    store.replace_remote_claims(conn, "nodeA", "work", [_row()])
    store.replace_remote_claims(conn, "nodeB", "new", [_row()])
    store.replace_remote_claims(conn, "nodeA", "work", [])
    assert [c["laptop"] for c in store.list_remote_claims(conn)] == ["new"]


def test_the_claims_of_a_removed_laptop_are_deleted(conn):
    store.replace_remote_claims(conn, "nodeA", "work", [_row()])
    store.replace_remote_claims(conn, "nodeB", "new", [_row()])
    store.prune_remote_claims(conn, {"nodeB"})
    assert [c["laptop"] for c in store.list_remote_claims(conn)] == ["new"]


def test_a_malformed_row_is_skipped(conn):
    rows = [{}, _row(expires_in="soon"), _row(expires_in=-1), _row(resource="file:a.py")]
    store.replace_remote_claims(conn, "nodeA", "work", rows)
    assert [c["resource"] for c in store.list_remote_claims(conn)] == ["file:a.py"]


def test_only_claims_of_shared_projects_are_sent_with_the_seconds_left(conn):
    _claim(conn, project="/b/alpha", resource="push:alpha")
    _claim(conn, project="/b/secret", resource="push:secret")
    rows = store.export_claims(conn, frozenset({"alpha"}))
    assert [r["resource"] for r in rows] == ["push:alpha"]
    assert 590 < rows[0]["expires_in"] <= 600


def test_the_claim_and_claims_tools_show_the_other_laptop(two_projects):  # noqa: F811
    two_projects(111)
    with store.connect() as c:
        store.replace_remote_claims(
            c, "nodeA", "work", [_row(project_key="crm", resource="file:a.py")]
        )
    got = srv.claim(paths=["a.py", "b.py"])
    assert got["ok"] and got["resources"] == ["file:a.py", "file:b.py"]
    assert "file:a.py is also held" in got["warning"]
    assert [r.get("laptop") for r in srv.claims() if r["resource"] == "file:a.py"] == [None, "work"]


def test_a_claim_of_the_other_laptop_arrives_by_the_sync(home, machine_a, monkeypatch):  # noqa: F811
    proc, port, hello = machine_a
    my_port = _free_port()
    monkeypatch.setattr(lan, "lan_settings", lambda: {"port": my_port})
    svc = lan.start_service(lambda _m: None)
    assert svc is not None
    try:
        pair.join(svc.me, "127.0.0.1", port, hello["pin"], my_port)
        _ask(proc, {"op": "session"})
        _ask(proc, {"op": "claim", "resource": "push:alpha"})
        conn = store.connect()
        try:
            end = time.time() + 10
            while time.time() < end and not store.list_remote_claims(conn):
                svc.sync_once()
                time.sleep(0.2)
            got = _claim(conn)
            assert got["ok"] is True
            assert got["held_elsewhere"][0]["holder"] == "@ana"
        finally:
            conn.close()
    finally:
        svc.close()
