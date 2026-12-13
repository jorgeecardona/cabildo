"""``usage.by_group``: estimated dollars of each project and each role."""

import pytest

from cabildo import store, usage
from tests.conftest import make_session

OPUS = "claude-opus-5-5"  # output is $20 per million tokens
MILLION = 1_000_000


def reply(conn, message_id, session_id, *, output=MILLION, model=OPUS, ts=1000.0):
    conn.execute(
        "INSERT INTO usage_messages (message_id, ts, session_id, agent_id, project, model,"
        " input, output, cache_read, cache_write) VALUES (?, ?, ?, NULL, 'folder', ?, 0, ?, 0, 0)",
        (message_id, ts, session_id, model, output),
    )
    conn.commit()


def by_name(groups):
    return {g.name: g for g in groups}


def test_a_project_is_the_cabildo_project_of_its_sessions(conn):
    make_session(conn, "s1", project_name="statsx")
    make_session(conn, "s2", project_name="statsx")
    make_session(conn, "s3", project_name="crm")
    reply(conn, "m1", "s1")
    reply(conn, "m2", "s2", output=MILLION // 2)
    reply(conn, "m3", "s3")
    got = by_name(usage.by_group(conn, 0.0, "project"))
    assert got["statsx"].cost == pytest.approx(30.0)
    assert got["statsx"].sessions == 2
    assert got["crm"].cost == pytest.approx(20.0)


def test_groups_come_dearest_first(conn):
    make_session(conn, "s1", project_name="small")
    make_session(conn, "s2", project_name="big")
    reply(conn, "m1", "s1", output=MILLION // 10)
    reply(conn, "m2", "s2")
    assert [g.name for g in usage.by_group(conn, 0.0, "project")] == ["big", "small"]


def test_a_role_is_the_one_the_session_holds(conn):
    make_session(conn, "s1")
    store.set_role(conn, "s1", "pm")
    make_session(conn, "s2")
    reply(conn, "m1", "s1")
    reply(conn, "m2", "s2")
    got = by_name(usage.by_group(conn, 0.0, "role"))
    assert got["pm"].cost == pytest.approx(20.0)
    assert got[usage.NO_ROLE].cost == pytest.approx(20.0)


def test_an_instance_of_a_role_counts_under_the_base_role(conn):
    make_session(conn, "s1")
    make_session(conn, "s2")
    store.set_role(conn, "s1", "staff-engineer:musil#12")
    store.set_role(conn, "s2", "staff-engineer:statsx#3")
    reply(conn, "m1", "s1")
    reply(conn, "m2", "s2")
    got = by_name(usage.by_group(conn, 0.0, "role"))
    assert list(got) == ["staff-engineer"]
    assert got["staff-engineer"].sessions == 2


def test_a_session_with_no_row_is_unknown_and_never_dropped(conn):
    reply(conn, "m1", "gone")
    assert by_name(usage.by_group(conn, 0.0, "project"))[usage.NO_PROJECT].cost == pytest.approx(
        20.0
    )


def test_a_model_without_a_price_is_reported_as_unpriced_not_free(conn):
    make_session(conn, "s1", project_name="statsx")
    reply(conn, "m1", "s1", model="claude-unknown-9", output=1234)
    group = by_name(usage.by_group(conn, 0.0, "project"))["statsx"]
    assert group.cost == 0.0
    assert group.unpriced == 1234


def test_replies_before_since_are_left_out(conn):
    make_session(conn, "s1", project_name="statsx")
    reply(conn, "old", "s1", ts=10.0)
    reply(conn, "new", "s1", ts=5000.0)
    assert by_name(usage.by_group(conn, 1000.0, "project"))["statsx"].cost == pytest.approx(20.0)


def test_another_key_is_refused(conn):
    with pytest.raises(ValueError, match="project"):
        usage.by_group(conn, 0.0, "model")
