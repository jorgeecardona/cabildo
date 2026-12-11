"""route: picks send, start or ask for a goal from who_knows evidence."""

from __future__ import annotations

from cabildo import knows, router


def agent(name: str = "swift-fox", *, active: bool = True, matches: int = 3) -> knows.Agent:
    return knows.Agent("s1", name, "", active, 0.0, matches)


def match(
    project: str, score: float, *, agents: tuple[knows.Agent, ...] = (), reach: str = "linked"
) -> knows.Match:
    return knows.Match(project, score, reach, "", (), {}, agents, ())


CWDS = {"tyko": "/repo/tyko", "timbre": "/repo/timbre"}


def test_a_goal_with_no_match_asks() -> None:
    r = router.decide("do a thing", [], CWDS)
    assert r.action == "ask"
    assert r.next_call == {}


def test_weak_evidence_asks() -> None:
    r = router.decide("do a thing", [match("tyko", 5.0)], CWDS)
    assert r.action == "ask"


def test_an_active_agent_in_the_best_project_gets_a_message() -> None:
    r = router.decide("tyko dataset versions", [match("tyko", 90.0, agents=(agent(),))], CWDS)
    assert r.action == "send"
    assert r.next_call["tool"] == "send"
    assert r.next_call["args"]["to"] == "s1"
    assert "tyko dataset versions" in r.next_call["args"]["body"]


def test_an_inactive_agent_is_not_messaged_so_a_sibling_starts() -> None:
    m = match("tyko", 90.0, agents=(agent(active=False),))
    r = router.decide("tyko dataset versions", [m], CWDS)
    assert r.action == "start"
    assert r.next_call["tool"] == "sibling_start"
    assert r.next_call["args"]["cwd"] == "/repo/tyko"


def test_the_agent_with_most_matches_is_chosen() -> None:
    a = knows.Agent("s1", "a", "", True, 0.0, 1)
    b = knows.Agent("s2", "b", "", True, 0.0, 5)
    r = router.decide("tyko", [match("tyko", 90.0, agents=(a, b))], CWDS)
    assert r.next_call["args"]["to"] == "s2"


def test_two_close_projects_ask() -> None:
    r = router.decide("export", [match("tyko", 90.0), match("timbre", 80.0)], CWDS)
    assert r.action == "ask"
    assert [c.project for c in r.candidates] == ["tyko", "timbre"]


def test_a_clear_winner_over_a_second_project_routes() -> None:
    r = router.decide("export", [match("tyko", 90.0), match("timbre", 30.0)], CWDS)
    assert r.action == "start"


def test_a_project_you_cannot_see_asks() -> None:
    m = match("tyko", 90.0, reach="request_access")
    assert router.decide("tyko", [m], CWDS).action == "ask"


def test_no_known_folder_asks() -> None:
    assert router.decide("tyko", [match("tyko", 90.0)], {}).action == "ask"


def test_a_project_named_in_the_goal_wins_over_a_higher_score() -> None:
    ms = [match("timbre", 90.0), match("tyko", 40.0, agents=(agent(),))]
    r = router.decide("tyko dataset versions", ms, CWDS, router.named("tyko dataset", {"tyko"}))
    assert r.action == "send"
    assert r.candidates[0].project == "tyko"


def test_a_named_project_with_no_records_still_starts_a_sibling() -> None:
    r = router.decide("tyko x", [], CWDS, frozenset({"tyko"}))
    assert r.action == "start"


def test_two_named_projects_fall_back_to_the_scores() -> None:
    said = router.named("tyko and timbre", {"tyko", "timbre"})
    assert router.decide("tyko and timbre", [], CWDS, said).action == "ask"


def test_named_matches_whole_words_only() -> None:
    assert router.named("the paasword", {"paas"}) == frozenset()
    assert router.named("check paas.", {"paas"}) == frozenset({"paas"})


def test_a_tag_named_in_the_goal_sends_to_its_only_holder() -> None:
    r = router.decide("ideas on pricing", [match("tyko", 90.0)], CWDS, tagged=frozenset({"s9"}))
    assert r.action == "send"
    assert r.next_call["args"]["to"] == "s9"


def test_two_holders_of_the_tag_fall_back_to_the_project_and_prefer_a_holder() -> None:
    a = knows.Agent("s1", "a", "", True, 0.0, 5)
    b = knows.Agent("s2", "b", "", True, 0.0, 1)
    r = router.decide(
        "pricing", [match("tyko", 90.0, agents=(a, b))], CWDS, tagged=frozenset({"s2", "s3"})
    )
    assert r.next_call["args"]["to"] == "s2"


def test_holders_match_whole_words_of_the_goal() -> None:
    tags = {"s1": frozenset({"pricing"}), "s2": frozenset({"ops"})}
    assert router.holders("ideas on Pricing.", tags) == frozenset({"s1"})
    assert router.holders("workshops", tags) == frozenset()
