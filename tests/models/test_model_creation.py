"""Model check of the creation tree (LIFE-2)."""

from __future__ import annotations

from dataclasses import replace

import pytest

pytest.importorskip("musil")  # Python >=3.12
from musil import Action, check
from musil.machine import Machine, MemoryStore, Refused

from cabildo import creation
from cabildo.creation import OPERATOR, Agent, Tree, action_name

IDS = ("a", "b", "c")


def _machine(*agents: Agent, ids: tuple[str, ...] = IDS, max_depth: int = 2) -> Machine[Tree]:
    tree = Tree().put(*agents)
    return Machine(creation.model(ids, tree, max_depth), MemoryStore(tree))


def test_every_reachable_tree_holds_the_invariants() -> None:
    result = check(creation.model(IDS, max_depth=1))
    assert result.ok, result


def test_four_agents_reach_the_depth_limit() -> None:
    result = check(creation.model(("a", "b", "c", "d")))
    assert result.ok, result


def test_a_delete_that_leaves_the_children_would_break_the_tree() -> None:
    def forgets(t: Tree) -> Tree:
        a = t.get("a")
        return t if a is None else t.put(replace(a, session=False, deleted=True))

    model = creation.model(IDS, max_depth=1)
    broken = Action("delete operator a", lambda t: t.get("a") is not None, forgets)

    result = check(replace(model, actions=[*model.actions, broken]))

    assert not result.ok
    assert result.invariant == "a creator exists or is the operator"


@pytest.mark.parametrize("verb", ["stop", "delete"])
def test_only_the_creator_or_the_operator_ends_or_deletes(verb: str) -> None:
    session = verb != "delete"
    machine = _machine(
        Agent("a", session=True),
        Agent("b", session=True),
        Agent("c", creator="a", session=session),
    )

    with pytest.raises(Refused):
        machine.apply(action_name(verb, "b", "c"))
    machine.apply(action_name(verb, "a", "c"))


def test_the_depth_limit() -> None:
    machine = _machine(Agent("a", session=True), Agent("b", creator="a", session=True), max_depth=1)

    with pytest.raises(Refused):
        machine.apply(action_name("create", "b", "c"))
    assert machine.apply(action_name("create", "a", "c")).depth("c") == 1


def test_a_delete_gives_the_children_to_the_creator() -> None:
    machine = _machine(Agent("a", session=True), Agent("b", creator="a"), Agent("c", creator="b"))

    tree = machine.apply(action_name("delete", "a", "b"))

    assert tree.get("c") == Agent("c", creator="a")


def test_a_running_agent_is_not_deleted() -> None:
    machine = _machine(Agent("a", session=True))

    with pytest.raises(Refused):
        machine.apply(action_name("delete", OPERATOR, "a"))


def test_a_replace_moves_the_creator_and_the_children() -> None:
    machine = _machine(
        Agent("a", session=True),
        Agent("b", creator="a", session=True, keep=True),
        Agent("d", creator="b", session=True),
        ids=("a", "b", "c", "d"),
    )

    tree = machine.apply(action_name("replace", "b", "c"))

    assert tree.get("c") == Agent("c", creator="a", session=True, keep=True)
    assert tree.get("d") == Agent("d", creator="c", session=True)
    assert tree.get("b") == Agent("b", creator="a", keep=True)


def test_a_question_goes_to_the_nearest_ancestor_with_a_session() -> None:
    tree = Tree().put(Agent("a", session=True), Agent("b", creator="a"), Agent("c", creator="b"))

    assert tree.asks("c") == "a"
    assert tree.put(Agent("a")).asks("c") == OPERATOR


def test_only_the_operator_keeps_an_agent() -> None:
    machine = _machine(Agent("a", session=True), Agent("c", creator="a", session=True))

    with pytest.raises(Refused):
        machine.apply(action_name("keep", "a", "c"))
    assert machine.apply(action_name("keep", OPERATOR, "c")).get("c").keep  # type: ignore[union-attr]


def test_cabildo_finishes_an_idle_agent_of_another_agent_but_not_a_kept_one() -> None:
    machine = _machine(Agent("a", session=True), Agent("c", creator="a", session=True))

    assert not machine.apply(action_name("finish", "cabildo", "c")).get("c").session  # type: ignore[union-attr]

    kept = _machine(Agent("a", session=True), Agent("c", creator="a", session=True, keep=True))
    with pytest.raises(Refused):
        kept.apply(action_name("finish", "cabildo", "c"))


def test_cabildo_does_not_finish_what_the_operator_created() -> None:
    machine = _machine(Agent("c", session=True))

    with pytest.raises(Refused):
        machine.apply(action_name("finish", "cabildo", "c"))
