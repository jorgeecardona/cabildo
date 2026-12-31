"""Model check of the lifetime of a conversation (LIFE-1).

``lifetime.MODEL`` is checked alone, and then with two callers that start the same
conversation: the workspace and the daemon. The property is that a conversation never has
two processes. A start that reads the row and writes it in one step holds it; a start that
reads first and starts later does not.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

import pytest

pytest.importorskip("musil")  # Python >=3.12
from musil import Action, Model, check, check_liveness
from musil.machine import Machine, MemoryStore, Refused

from cabildo import lifetime
from cabildo.lifetime import ENDED, UP, Life


def test_every_reachable_state_holds_the_invariants() -> None:
    result = check(lifetime.MODEL)
    assert result.ok, result


def test_every_session_can_end() -> None:
    result = check_liveness(
        lifetime.MODEL,
        goal=lambda s: s.state == ENDED,
        leadsto_from=lambda s: s.state in UP,
        fair=["end"],
    )
    assert result.ok, result


def test_a_second_resume_is_refused() -> None:
    machine = Machine(lifetime.MODEL, MemoryStore(Life(ENDED, transcript=True)))
    machine.apply("resume")

    with pytest.raises(Refused):
        machine.apply("resume")


def test_there_is_nothing_to_resume_without_a_transcript() -> None:
    machine = Machine(lifetime.MODEL, MemoryStore(Life()))
    machine.apply("start")
    machine.apply("end")

    with pytest.raises(Refused):
        machine.apply("resume")


def test_cabildo_does_not_resume_what_it_was_told_to_leave() -> None:
    machine = Machine(lifetime.MODEL, MemoryStore(Life(ENDED, transcript=True)))
    machine.apply("stop_resuming")

    with pytest.raises(Refused):
        machine.apply("keep_resume")
    assert machine.apply("resume") == Life("starting", transcript=True)


# --- two callers that start one conversation -----------------------------------------


@dataclass(frozen=True)
class Two:
    """The row, the processes that run the conversation, and the callers that have read the
    row as resumable and not started their process yet.
    """

    life: Life = field(default_factory=lambda: Life(ENDED, transcript=True))
    processes: int = 0
    read_it: frozenset[str] = frozenset()


CALLERS = ("workspace", "daemon")
RESUME = next(a for a in lifetime.MODEL.actions if a.name == "resume")
END = next(a for a in lifetime.MODEL.actions if a.name == "end")


def _end() -> Action[Two]:
    return Action(
        "exit",
        lambda s: s.processes > 0,
        lambda s: replace(
            s,
            processes=s.processes - 1,
            life=END.apply(s.life) if END.enabled(s.life) else s.life,
        ),
    )


def _one_step(caller: str) -> list[Action[Two]]:
    return [
        Action(
            f"resume_{caller}",
            lambda s: RESUME.enabled(s.life),
            lambda s: replace(s, life=RESUME.apply(s.life), processes=s.processes + 1),
        )
    ]


def _two_steps(caller: str) -> list[Action[Two]]:
    return [
        Action(
            f"read_{caller}",
            lambda s, c=caller: RESUME.enabled(s.life) and c not in s.read_it,
            lambda s, c=caller: replace(s, read_it=s.read_it | {c}),
        ),
        Action(
            f"spawn_{caller}",
            lambda s, c=caller: c in s.read_it and s.processes < 2,
            lambda s, c=caller: replace(
                s,
                read_it=s.read_it - {c},
                processes=s.processes + 1,
                life=replace(s.life, state="starting"),
            ),
        ),
    ]


def _model(actions) -> Model[Two]:
    return Model(
        init=Two(),
        actions=[*[a for c in CALLERS for a in actions(c)], _end()],
        invariants={"one process per conversation": lambda s: s.processes <= 1},
    )


def test_a_resume_in_one_step_gives_one_process() -> None:
    result = check(_model(_one_step))
    assert result.ok, result


def test_a_read_and_a_later_start_gives_two_processes() -> None:
    result = check(_model(_two_steps))
    assert not result.ok
    assert result.invariant == "one process per conversation"
