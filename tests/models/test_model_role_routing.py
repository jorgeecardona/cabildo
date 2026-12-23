"""Model-driven check of cabildo's route-by-role fan-out (send_to_role).

send_to_role reads who holds a role and then sends each holder a DM. Those are two steps.
The property: a DM is posted only to an agent that holds the role at that moment.

Two models:
  * one write transaction -- the code (store.post_to_role_holders): the read and the DMs are
    inside ``BEGIN IMMEDIATE``, so no role changes between them. The property holds.
  * no transaction -- the two steps with nothing around them. An agent that drops the role
    in between still gets the DM. musil finds the interleaving.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

import pytest

pytest.importorskip("musil")  # dev-only, needs Python >=3.12
from musil import Action, Model, check

TARGET = "reviewer"


@dataclass(frozen=True)
class Routing:
    """One router (agent a) fanning out to role TARGET, and one peer (agent b)
    whose role can change. ``b_role`` is b's current role; ``snapshot`` is the
    recipient set the naive router captured; ``phase`` tracks the route; and
    ``bad_delivery`` records a message that pushed on a non-holder.
    """

    b_role: str = TARGET
    snapshot: tuple[str, ...] | None = None
    phase: str = "idle"
    bad_delivery: bool = False


NO_MISROUTE = {
    # The property that matters: role-targeted work never pushes on an agent that
    # does not hold the role when the message is posted.
    "no-misroute": lambda s: not s.bad_delivery,
}


def _actions(*, locked: bool) -> list[Action]:
    """Read the holders, then post. With ``locked``, b cannot change its role in between."""
    may_change = ("idle",) if locked else ("idle", "routing")
    return [
        Action(
            "read_holders",
            lambda s: s.phase == "idle",
            lambda s: replace(s, phase="routing", snapshot=(("b",) if s.b_role == TARGET else ())),
        ),
        Action(
            "b_change_role",
            lambda s: s.phase in may_change,
            lambda s: replace(s, b_role="none" if s.b_role == TARGET else TARGET),
        ),
        Action(
            "post",
            lambda s: s.phase == "routing",
            lambda s: replace(
                s,
                phase="done",
                bad_delivery=("b" in (s.snapshot or ()) and s.b_role != TARGET),
            ),
        ),
    ]


def test_route_in_one_transaction_never_misroutes():
    model = Model(
        init=Routing(),
        actions=_actions(locked=True),
        invariants=NO_MISROUTE,
        # A finished route is a legitimate stop, not a deadlock.
        terminal=lambda s: s.phase == "done",
    )
    result = check(model)
    assert result.ok, f"{result.invariant}: {[step.action for step in result.trace]}"
    assert result.states_explored >= 3  # b=reviewer, b=none, and a done state


def test_route_without_a_transaction_misroutes():
    model = Model(
        init=Routing(),
        actions=_actions(locked=False),
        invariants=NO_MISROUTE,
        terminal=lambda s: s.phase == "done",
    )
    result = check(model)
    assert not result.ok
    assert result.kind == "invariant"
    assert result.invariant == "no-misroute"
    # The counterexample is the interleaving: read while b is a reviewer,
    # b drops the role, then post to the old list.
    actions = [step.action for step in result.trace]
    assert "read_holders" in actions
    assert "b_change_role" in actions
    assert "post" in actions
