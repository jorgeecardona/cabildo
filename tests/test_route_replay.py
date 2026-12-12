"""route_replay: rates of hit, ask and wrong send."""

from __future__ import annotations

import time

import pytest

from cabildo import hours, route_replay, router, store
from cabildo.route_replay import Outcome
from tests.conftest import make_session

DAY = 86400.0


def out(project: str, chose: str, *, listed: bool = False) -> Outcome:
    return Outcome(project, chose, "send" if chose else "ask", listed, False)


def test_rates_split_hit_ask_and_wrong_send() -> None:
    r = route_replay.rates(
        [out("a", "a"), out("a", "a"), out("a", "b"), out("a", "", listed=True), out("a", "")]
    )
    assert (r.total, r.hit, r.wrong, r.ask) == (5, 0.4, 0.2, 0.4)
    assert r.listed == 0.5


def test_rates_of_nothing_are_zero() -> None:
    assert route_replay.rates([]).total == 0


def test_outcome_of_an_ask_has_no_chosen_project() -> None:
    prompt = hours.Prompt(1.0, "a", "s", "fix the export of invoices")
    plan = router.Route("ask", prompt.body, "tie", (), {})
    got = route_replay.outcome(prompt, plan, frozenset({"a"}))
    assert got.chose == ""
    assert not got.in_candidates


def say(conn, sid: str, project: str, text: str, ago: float, uuid: str) -> None:
    conn.execute(
        "INSERT INTO transcript_messages(session_id, uuid, ts, role, project_name, body) "
        "VALUES(?,?,?,?,?,?)",
        (sid, uuid, time.time() - ago * DAY, "user", project, text),
    )
    conn.commit()


def test_a_prompt_is_replayed_with_only_the_records_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(router, "MIN_SCORE", 0.0)  # a tiny fixture scores far under a real bus
    conn = store.connect()
    make_session(conn, "a1", project="/repo/alpha", project_name="alpha")
    make_session(conn, "b1", project="/repo/beta", project_name="beta")
    for i in range(3):
        say(conn, "a1", "alpha", f"reconcile the invoice ledger entries batch {i}", 20 - i, f"a{i}")
        say(conn, "b1", "beta", f"restyle the landing page header banner {i}", 20 - i, f"b{i}")
    say(conn, "a1", "alpha", "reconcile the invoice ledger entries for december", 1, "last")
    unnamed, named = route_replay.replay(conn, time.time() - 2 * DAY)
    assert named == []
    assert [(o.project, o.chose) for o in unnamed] == [("alpha", "alpha")]
