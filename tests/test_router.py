"""route: picks send, start or ask for a goal from who_knows evidence."""

from __future__ import annotations

import json

import pytest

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


# --------------------------------------------------------------------------- #
# A goal that names a role
# --------------------------------------------------------------------------- #
def _role_route(action: str = "start") -> router.Route:
    cand = router.Candidate("alpha", 90.0, "your project", "/repo/alpha", None)
    return router.Route(action, "ask the pm about pricing", "why", (cand,), {"tool": "x"})  # type: ignore[arg-type]


@pytest.fixture
def role_specs(monkeypatch):
    from cabildo import config

    specs = {
        "pm": config.Role("pm", "Needs.", max=1, model="opus", prompt="Read product/."),
        "docs": config.Role("docs", "Docs."),
    }
    monkeypatch.setattr(config, "role_specs", lambda *a, **k: dict(specs))
    monkeypatch.setattr(config, "roles", lambda *a, **k: {n: r.text for n, r in specs.items()})
    return specs


def test_a_named_role_with_no_holder_starts_a_sibling_with_its_model_and_prompt(conn, role_specs):
    r = router.with_role(conn, _role_route(), "ask the pm about pricing")
    assert r.action == "start" and r.next_call["tool"] == "sibling_start"
    args = r.next_call["args"]
    assert args["role"] == "pm" and args["model"] == "opus" and args["cwd"] == "/repo/alpha"
    assert args["prompt"].startswith("Read product/.\n\n")
    assert "ask the pm about pricing" in args["prompt"]


def test_a_role_without_a_model_passes_none(conn, role_specs):
    r = router.with_role(conn, _role_route(), "update the docs")
    assert r.next_call["args"]["role"] == "docs" and "model" not in r.next_call["args"]


def test_a_named_role_with_a_live_holder_sends_to_it(conn, role_specs):
    from cabildo import store
    from tests.conftest import make_session

    make_session(conn, "holder", handle="ana")
    make_session(conn, "me")
    store.take_role(conn, "holder", "pm")
    r = router.with_role(conn, _role_route("send"), "ask the pm about pricing", me="me")
    assert r.action == "send" and r.next_call["args"]["to"] == "holder"
    assert "@ana" in r.reason


def test_the_asker_holding_the_role_leaves_the_route_as_it_was(conn, role_specs):
    from cabildo import store
    from tests.conftest import make_session

    make_session(conn, "me")
    store.take_role(conn, "me", "pm")
    routed = _role_route()
    assert router.with_role(conn, routed, "ask the pm about pricing", me="me") is routed


@pytest.mark.parametrize("goal", ["tune the pricing", "the pm and docs", "pmo"])
def test_no_role_or_two_roles_leave_the_route_as_it_was(conn, role_specs, goal):
    routed = _role_route()
    assert router.with_role(conn, routed, goal) is routed


def test_an_ask_is_never_changed(conn, role_specs):
    routed = router.Route("ask", "pm", "thin", (), {})
    assert router.with_role(conn, routed, "pm") is routed


def test_a_folder_of_projects_is_not_a_project() -> None:
    paths = {
        "projects": "/home/u/projects",
        "crm": "/home/u/projects/crm",
        "tyko": "/home/u/projects/tyko",
        "crm2": "/home/u/projects-old/crm2",  # shares a name prefix, not a folder
    }
    assert router.ancestors(paths) == frozenset({"projects"})


def test_umbrellas_use_the_folder_with_most_sessions(tmp_path: object) -> None:
    from cabildo import store
    from tests.conftest import make_session

    conn = store.connect()
    for i in range(3):
        make_session(conn, f"u{i}", project="/home/u/projects", project_name="projects")
    make_session(conn, "x", project="/elsewhere/projects", project_name="projects")
    make_session(conn, "c", project="/home/u/projects/crm", project_name="crm")
    assert router.umbrellas(conn) == frozenset({"projects"})


def test_a_routed_message_starts_with_the_mark_that_who_knows_skips() -> None:
    text = router.brief("fix the export", "tyko")
    assert text.startswith(knows.ROUTE_MARK)
    assert not knows._worth_indexing("message", text)
    assert not knows._worth_indexing("prompt", "You were started by session abc. Do the thing now.")


def test_the_route_command_prints_the_plan_as_the_person(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from cabildo import cli, store
    from tests.conftest import make_session

    conn = store.connect()
    make_session(conn, "tyko1", project="/repo/tyko", project_name="tyko", handle="Ana")
    conn.close()
    assert cli.main(["route", "--json", "work", "on", "tyko"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["action"] == "send"
    assert plan["next_call"]["args"]["to"] == "tyko1"


def test_the_route_command_exits_1_when_it_must_ask(capsys: pytest.CaptureFixture[str]) -> None:
    from cabildo import cli

    assert cli.main(["route", "zzzz", "qqqq"]) == 1
    assert capsys.readouterr().out.startswith("ask:")


# --------------------------------------------------------------------------- #
# A goal that names a path of a role
# --------------------------------------------------------------------------- #
@pytest.fixture
def path_specs(monkeypatch, tmp_path):
    from cabildo import config

    root = tmp_path / "repo"
    for d in ("apps/api", "apps/api/v2", "apps/web", "packages/core"):
        (root / d).mkdir(parents=True)
    (root / ".git").mkdir()
    specs = {
        "api": config.Role("api", "Api.", paths=("apps/api",)),
        "v2": config.Role("v2", "V2.", paths=("apps/api/v2",)),
        "web": config.Role("web", "Web.", paths=("apps/web", "packages/core")),
        "twin": config.Role("twin", "Twin.", paths=("apps/web",)),
        "docs": config.Role("docs", "Docs."),
    }
    monkeypatch.setattr(config, "role_specs", lambda *a, **k: dict(specs))
    return root


def _path_route(root) -> router.Route:
    cand = router.Candidate("alpha", 90.0, "your project", str(root / "apps" / "web"), None)
    return router.Route("start", "g", "why", (cand,), {"tool": "x"})  # type: ignore[arg-type]


def test_a_path_in_the_goal_picks_the_role_that_holds_it(conn, path_specs):
    r = router.with_role(conn, _path_route(path_specs), "fix apps/api/main.py")
    assert r.next_call["args"]["role"] == "api"


def test_the_start_folder_is_the_role_path_under_the_repo_root(conn, path_specs):
    r = router.with_role(conn, _path_route(path_specs), "fix apps/api/main.py")
    assert r.next_call["args"]["cwd"] == str(path_specs / "apps" / "api")


def test_a_folder_name_that_only_starts_the_same_does_not_match(conn, path_specs):
    r = router.with_role(conn, _path_route(path_specs), "look at apps/api-gateway/x.py")
    assert r.next_call == {"tool": "x"}


def test_the_longest_folder_wins(conn, path_specs):
    r = router.with_role(conn, _path_route(path_specs), "fix apps/api/v2/routes.py")
    assert r.next_call["args"]["role"] == "v2"


def test_two_roles_with_the_same_folder_leave_the_route_as_it_was(conn, path_specs):
    r = router.with_role(conn, _path_route(path_specs), "fix apps/web/index.ts")
    assert r.next_call == {"tool": "x"}


def test_a_role_name_in_the_goal_beats_a_path(conn, path_specs):
    r = router.with_role(conn, _path_route(path_specs), "ask docs about packages/core/x.py")
    assert r.next_call["args"]["role"] == "docs"


def test_a_role_with_a_second_path_matches_it(conn, path_specs):
    r = router.with_role(conn, _path_route(path_specs), "see packages/core/x.py")
    assert r.next_call["args"]["role"] == "web"
    assert r.next_call["args"]["cwd"] == str(
        path_specs / "apps" / "web"
    )  # first folder that exists


def test_a_live_holder_of_a_path_role_gets_the_message(conn, path_specs):
    from cabildo import store
    from tests.conftest import make_session

    make_session(conn, "a")
    store.take_role(conn, "a", "api")
    r = router.with_role(conn, _path_route(path_specs), "fix apps/api/main.py")
    assert r.action == "send" and r.next_call["args"]["to"] == "a"
