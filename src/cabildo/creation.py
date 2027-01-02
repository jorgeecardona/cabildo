"""Who created which cabildo agent, and who may end or delete it (LIFE-2).

An **agent** is a conversation on disk (P-6, P-8). A Claude sub-agent of the Agent tool is not
one. Each agent has one **creator**: another agent, or the operator (``OPERATOR``, the empty
string). The creator controls the life of the agent: only it, or the operator, stops or
deletes it.

``model`` lists the changes of the tree that are allowed. A change that touches several agents
(a delete or a ``/clear`` moves children) is one action, so it is one transaction. This module
imports ``musil`` at the top: import it inside a function (REL-13).
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace

from musil import Action, Model

OPERATOR = ""
MAX_DEPTH = 2  # an agent the operator started is at depth 0
_ENDS_OR_DELETES = ("stop", "delete")


@dataclass(frozen=True, slots=True, order=True)
class Agent:
    """One conversation as a node of the creation tree."""

    id: str
    creator: str = OPERATOR
    session: bool = False  # it has an open session
    keep: bool = False  # cabildo does not end it when its creator has the answer (GC-5)
    deleted: bool = False


@dataclass(frozen=True, slots=True)
class Tree:
    """The agents, ordered by id, so that equal trees compare and hash as equal."""

    agents: tuple[Agent, ...] = ()

    def get(self, id_: str) -> Agent | None:
        """The agent ``id_``, or None."""
        return next((a for a in self.agents if a.id == id_), None)

    def put(self, *changed: Agent) -> Tree:
        """The tree with these agents added or replaced."""
        by_id = {a.id: a for a in self.agents} | {a.id: a for a in changed}
        return Tree(tuple(by_id[i] for i in sorted(by_id)))

    def children(self, id_: str) -> list[Agent]:
        """The agents that ``id_`` created, or took over from a deleted or replaced one."""
        return [a for a in self.agents if a.creator == id_]

    def ancestors(self, id_: str) -> Iterator[str]:
        """The creator of ``id_``, then the creator of that one, up to the operator.

        It stops at an agent it has already given, so a cycle ends.
        """
        given = {id_}
        agent = self.get(id_)
        while agent is not None and agent.creator != OPERATOR and agent.creator not in given:
            yield agent.creator
            given.add(agent.creator)
            agent = self.get(agent.creator)

    def depth(self, id_: str) -> int:
        """How many agents are above ``id_``: 0 when the operator created it."""
        return sum(1 for _ in self.ancestors(id_))

    def asks(self, id_: str) -> str:
        """Who a question of ``id_`` goes to: the nearest ancestor with a session, else the
        operator (ATTN-10).
        """
        for above in self.ancestors(id_):
            agent = self.get(above)
            if agent is not None and agent.session:
                return above
        return OPERATOR


def action_name(verb: str, by: str, on: str) -> str:
    """The name of the action in which ``by`` does ``verb`` to the agent ``on``."""
    return f"{verb} {by or 'operator'} {on}"


def _controls(tree: Tree, by: str, on: str) -> bool:
    """Whether ``by`` may stop or delete ``on``: its creator, or the operator."""
    agent = tree.get(on)
    if agent is None or agent.deleted:
        return False
    return by == OPERATOR or (by == agent.creator and _acts(tree, by))


def _acts(tree: Tree, by: str) -> bool:
    """Whether ``by`` can do something now: the operator, or an agent with a session."""
    if by == OPERATOR:
        return True
    agent = tree.get(by)
    return agent is not None and agent.session


def _set(tree: Tree, id_: str, **changes: bool) -> Tree:
    agent = tree.get(id_)
    return tree if agent is None else tree.put(replace(agent, **changes))


def create(by: str, child: str, max_depth: int = MAX_DEPTH) -> Action[Tree]:
    """``by`` starts a new agent (``sibling_start``, ``request spawn``, a person)."""
    return Action(
        action_name("create", by, child),
        lambda t: (
            t.get(child) is None
            and _acts(t, by)
            and (by == OPERATOR or t.depth(by) + 1 <= max_depth)
        ),
        lambda t: t.put(Agent(child, creator=by, session=True)),
    )


def resume(id_: str) -> Action[Tree]:
    """A new session of an agent that has none."""

    def enabled(t: Tree) -> bool:
        a = t.get(id_)
        return a is not None and not a.session and not a.deleted

    return Action(
        action_name("resume", OPERATOR, id_), enabled, lambda t: _set(t, id_, session=True)
    )


def exit_(id_: str) -> Action[Tree]:
    """The session ends by itself: its process exits, or it calls ``end_session``. The agent
    and its children stay as they are, because it can be resumed.
    """

    def enabled(t: Tree) -> bool:
        a = t.get(id_)
        return a is not None and a.session

    return Action(action_name("exit", id_, id_), enabled, lambda t: _set(t, id_, session=False))


def stop(by: str, on: str) -> Action[Tree]:
    """The creator or the operator ends the session (``sibling_kill``, GC-5)."""

    def enabled(t: Tree) -> bool:
        a = t.get(on)
        return _controls(t, by, on) and a is not None and a.session

    return Action(action_name("stop", by, on), enabled, lambda t: _set(t, on, session=False))


def keep(by: str, on: str) -> Action[Tree]:
    """A person (or a role with ``keep``, for the operator) says that cabildo must not end the
    agent. The agent that created it cannot (LIFE-7).
    """

    def enabled(t: Tree) -> bool:
        a = t.get(on)
        return by == OPERATOR and a is not None and not a.deleted

    return Action(action_name("keep", by, on), enabled, lambda t: _set(t, on, keep=True))


def finish(on: str) -> Action[Tree]:
    """Cabildo ends the session of an agent that another agent created, when it is idle and its
    job is done, its creator has no session, or it has been idle for hours (``finishing``,
    LIFE-7). Never a kept agent, never one the operator created. The agent stays on disk.
    """

    def enabled(t: Tree) -> bool:
        a = t.get(on)
        return a is not None and a.session and not a.keep and a.creator != OPERATOR

    return Action(
        action_name("finish", "cabildo", on), enabled, lambda t: _set(t, on, session=False)
    )


def delete(by: str, on: str) -> Action[Tree]:
    """The creator or the operator deletes an agent that has no session (``sessions_trash``).

    Its children go to its creator, which is the operator when it has none.
    """

    def enabled(t: Tree) -> bool:
        a = t.get(on)
        return _controls(t, by, on) and a is not None and not a.session

    def apply(t: Tree) -> Tree:
        gone = t.get(on)
        if gone is None:
            return t
        moved = [replace(c, creator=gone.creator) for c in t.children(on)]
        return t.put(replace(gone, deleted=True), *moved)

    return Action(action_name("delete", by, on), enabled, apply)


def replaced(old: str, new: str) -> Action[Tree]:
    """``/clear`` or ``restart``: the work goes on in a new conversation. It takes the creator,
    ``keep`` and the children of the old one, which stays on disk with no session.
    """

    def enabled(t: Tree) -> bool:
        a, b = t.get(old), t.get(new)
        fresh = b is None or (b.creator == OPERATOR and not b.deleted and not t.children(new))
        return (
            a is not None and not a.deleted and old != new and fresh and old not in t.ancestors(new)
        )

    def apply(t: Tree) -> Tree:
        a = t.get(old)
        if a is None:
            return t
        moved = [replace(c, creator=new) for c in t.children(old) if c.id != new]
        heir = Agent(new, creator=a.creator, session=True, keep=a.keep)
        return t.put(replace(a, session=False), heir, *moved)

    return Action(action_name("replace", old, new), enabled, apply)


def actions(tree: Tree, ids: Iterable[str], max_depth: int = MAX_DEPTH) -> list[Action[Tree]]:
    """Every action that the operator and the agents ``ids`` could ask for."""
    ids = tuple(ids)
    out: list[Action[Tree]] = []
    for on in ids:
        out += [resume(on), exit_(on), finish(on)]
        for by in (OPERATOR, *ids):
            if by == on:
                continue
            out += [create(by, on, max_depth), stop(by, on), keep(by, on), delete(by, on)]
        out += [replaced(on, new) for new in ids if new != on]
    return out


def _no_cycle(tree: Tree) -> bool:
    return all(a.id not in {a.creator, *tree.ancestors(a.creator)} for a in tree.agents)


def _creators_exist(tree: Tree) -> bool:
    for a in tree.agents:
        if a.creator != OPERATOR:
            above = tree.get(a.creator)
            if above is None or above.deleted:
                return False
    return True


def _only_creator_or_operator(before: Tree, name: str, after: Tree) -> bool:
    verb, by, on = name.split(" ", 2)
    if verb not in _ENDS_OR_DELETES:
        return True
    agent = before.get(on)
    return by == "operator" or (agent is not None and agent.creator == by)


def _keep_protects(before: Tree, name: str, after: Tree) -> bool:
    """Cabildo's ``finish`` never ends a kept agent or one the operator created."""
    verb, _by, on = name.split(" ", 2)
    agent = before.get(on)
    return verb != "finish" or (agent is not None and not agent.keep and agent.creator != OPERATOR)


def model(ids: Iterable[str], init: Tree | None = None, max_depth: int = MAX_DEPTH) -> Model[Tree]:
    """The model of the tree, with the actions of the agents ``ids`` and the operator.

    A check gives it a few ids from an empty tree. The store gives it the stored tree and the
    ids that one change names.
    """
    ids = tuple(ids)
    return Model(
        init=Tree() if init is None else init,
        actions=actions(Tree(), ids, max_depth),
        invariants={
            "a creator exists or is the operator": _creators_exist,
            "no cycle": _no_cycle,
            "the depth limit": lambda t: all(t.depth(a.id) <= max_depth for a in t.agents),
            "a deleted agent has no session": lambda t: (
                not any(a.session and a.deleted for a in t.agents)
            ),
        },
        edge_invariants={
            "only the creator or the operator ends or deletes": _only_creator_or_operator,
            "keep protects": _keep_protects,
        },
        terminal=lambda t: bool(t.agents) and all(a.deleted for a in t.agents),
    )
