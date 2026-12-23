"""Cross-project consent: grants, topic gating, and the discovery directory
(issue #26). The data layer only — enforcement wiring is tested through the MCP
tools.
"""

from __future__ import annotations

import pytest
from musil.machine import Refused

from cabildo import grants, store
from tests.conftest import make_session


def test_grant_lifecycle_requested_granted_revoked(conn):
    gid = grants.apply(
        conn,
        grants.GrantKey.of("crm", "project", "paas", "send"),
        "request",
        requested_by="s-crm",
    )
    # A mere request grants nothing.
    assert store.has_grant(conn, "crm", "project", "paas", "send") is False
    grants.decide(conn, gid, "grant", by="s-paas")
    assert store.has_grant(conn, "crm", "project", "paas", "send") is True
    # Directional: the reverse is not implied.
    assert store.has_grant(conn, "paas", "project", "crm", "send") is False
    # And the other capability is not implied either.
    assert store.has_grant(conn, "crm", "project", "paas", "listen") is False
    grants.decide(conn, gid, "revoke", by="s-paas")
    assert store.has_grant(conn, "crm", "project", "paas", "send") is False


def test_grant_is_case_insensitive_for_project_and_topic(conn):
    grants.apply(
        conn,
        grants.GrantKey.of("CRM", "topic", "War-Room", "listen"),
        "admit",
        by="s-paas",
    )
    assert store.has_grant(conn, "crm", "topic", "war-room", "listen") is True


def test_a_second_request_keeps_the_one_row(conn):
    a = grants.apply(
        conn,
        grants.GrantKey.of("crm", "project", "paas", "send"),
        "request",
        requested_by="s1",
    )
    with pytest.raises(Refused):
        grants.apply(conn, grants.GrantKey.of("crm", "project", "paas", "send"), "request")
    assert store.get_grant(conn, a) is not None
    assert len(store.list_grants(conn, grantee="crm")) == 1


def test_list_grants_filters(conn):
    grants.apply(
        conn,
        grants.GrantKey.of("crm", "project", "paas", "send"),
        "admit",
        by="x",
    )
    grants.apply(
        conn,
        grants.GrantKey.of("crm", "project", "paas", "listen"),
        "request",
        requested_by="y",
    )
    assert len(store.list_grants(conn, grantee="crm")) == 2
    assert len(store.list_grants(conn, grantee="crm", status="granted")) == 1
    assert len(store.list_grants(conn, grantee="crm", status="requested")) == 1


def test_topic_gating_defaults_open(conn):
    store.ensure_topic(conn, "general")
    assert store.topic_is_gated(conn, "general") is False
    store.set_topic_gated(conn, "war-room", True)
    assert store.topic_is_gated(conn, "war-room") is True
    gated = {t["name"]: t["gated"] for t in store.list_topics(conn)}
    assert gated["war-room"] is True
    assert gated["general"] is False


def test_directory_lists_active_projects_without_messages(conn):
    make_session(conn, "a1", project="/r/crm", project_name="crm")
    make_session(conn, "a2", project="/r/crm", project_name="crm")
    make_session(conn, "b1", project="/r/paas", project_name="paas")
    store.set_role(conn, "a1", "reviewer", "reviews PRs")
    d = {row["project"].lower(): row for row in store.directory(conn)}
    assert d["crm"]["agents"] == 2
    assert d["paas"]["agents"] == 1
    assert "reviewer" in d["crm"]["roles"]
    # Discovery, not delivery: no message/body field is exposed.
    assert all("body" not in row and "messages" not in row for row in store.directory(conn))


def _requested(conn):
    key = grants.GrantKey.of("crm", "project", "paas", "send")
    return key, grants.apply(conn, key, "request", requested_by="s-crm")


@pytest.mark.parametrize(("first", "second"), [("deny", "grant"), ("grant", "deny")])
def test_a_second_decision_is_refused_and_the_first_stays(conn, first, second):
    _key, gid = _requested(conn)
    status = grants.decide(conn, gid, first, by="s-paas")
    with pytest.raises(Refused):
        grants.decide(conn, gid, second, by="s-other")
    row = store.get_grant(conn, gid)
    assert row is not None
    assert (row["status"], row["decided_by"]) == (status, "s-paas")


def test_a_request_does_not_reset_a_granted_row(conn):
    key, gid = _requested(conn)
    grants.decide(conn, gid, "grant", by="s-paas")
    with pytest.raises(Refused):
        grants.apply(conn, key, "request", requested_by="s-crm")
    assert store.has_grant(conn, "crm", "project", "paas", "send") is True


@pytest.mark.parametrize("decisions", [["deny"], ["grant", "revoke"]])
def test_a_denied_or_revoked_grant_can_be_requested_again(conn, decisions):
    key, gid = _requested(conn)
    for action in decisions:
        grants.decide(conn, gid, action, by="s-paas")
    assert grants.apply(conn, key, "request", requested_by="s-new") == gid
    row = store.get_grant(conn, gid)
    assert row is not None
    assert (row["status"], row["requested_by"], row["decided_at"]) == ("requested", "s-new", None)


def test_a_write_on_a_status_that_changed_writes_nothing(conn):
    key, gid = _requested(conn)
    grants.decide(conn, gid, "deny", by="s-paas")
    late = grants.GrantStore(conn, key, by="s-other")
    assert late.compare_and_set("requested", "granted") is False
    assert late.compare_and_set(grants.NONE, "granted") is False
    row = store.get_grant(conn, gid)
    assert row is not None
    assert (row["status"], row["decided_by"]) == ("denied", "s-paas")
