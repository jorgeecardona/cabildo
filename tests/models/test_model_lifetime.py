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

from cabildo import lifetime, lifetime_store, store
from cabildo.lifetime import (
    CRASHED,
    DOWN,
    ENDED,
    IDLE,
    LOST,
    START_FAILED,
    STARTING,
    UP,
    WORKING,
    Life,
)


def test_every_reachable_state_holds_the_invariants() -> None:
    result = check(lifetime.MODEL)
    assert result.ok, result


def test_every_session_can_end() -> None:
    """From every state, when no person starts one more process."""
    result = check_liveness(
        replace(lifetime.MODEL, actions=[a for a in lifetime.MODEL.actions if a.name != "join"]),
        goal=lambda s: s.state in DOWN,
        leadsto_from=lambda s: s.state in UP,
        fair=["leave", "end", "lose"],
    )
    assert result.ok, result


@pytest.mark.parametrize(
    ("state", "action", "after"),
    [
        (STARTING, "fail_start", START_FAILED),
        (WORKING, "crash", CRASHED),
        (IDLE, "lose", LOST),
    ],
)
def test_a_session_that_fails_is_over_and_can_be_resumed(
    state: str, action: str, after: str
) -> None:
    store = MemoryStore(Life(state, transcript=True, holds_role=True))
    machine = Machine(lifetime.MODEL, store)

    failed = machine.apply(action)

    assert (failed.state, failed.holds_role, failed.do_not_resume) == (after, False, False)
    assert machine.apply("keep_resume").state == STARTING


def test_two_failed_starts_in_a_row_are_not_resumed_again() -> None:
    machine = Machine(lifetime.MODEL, MemoryStore(Life(ENDED, transcript=True)))
    machine.apply("keep_resume")
    machine.apply("fail_start")
    machine.apply("keep_resume")
    failed = machine.apply("fail_start")

    assert failed.do_not_resume
    with pytest.raises(Refused):
        machine.apply("keep_resume")
    assert machine.apply("resume").state == STARTING  # a person may still try


def test_a_hook_ends_the_row_of_failed_starts() -> None:
    machine = Machine(lifetime.MODEL, MemoryStore(Life(STARTING, transcript=True, failed_starts=1)))

    assert machine.apply("rest").failed_starts == 0


def test_a_stall_is_only_a_mark_and_a_hook_takes_it_off() -> None:
    machine = Machine(lifetime.MODEL, MemoryStore(Life(WORKING, transcript=True, holds_role=True)))

    assert machine.apply("stall") == Life(WORKING, transcript=True, holds_role=True, stuck=True)
    with pytest.raises(Refused):
        machine.apply("stall")  # so it is reported once
    assert not machine.apply("prompt").stuck


def test_an_idle_session_is_never_stuck() -> None:
    with pytest.raises(Refused):
        Machine(lifetime.MODEL, MemoryStore(Life(IDLE))).apply("stall")


def test_the_stored_rows_give_back_the_state_the_model_wrote(home) -> None:
    conn = store.connect()
    for action, state in (("start", STARTING), ("fail_start", START_FAILED)):
        assert lifetime_store.apply(conn, "c1", action).state == state
        assert lifetime_store.ConversationStore(conn, "c1").load().state == state
    conn.close()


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


# --- two processes that a person started on one conversation --------------------------


@dataclass(frozen=True)
class Typed:
    """The row, the processes that run the conversation, and whether it holds a claim."""

    life: Life = field(default_factory=lambda: Life(IDLE, transcript=True))
    running: frozenset[str] = frozenset({"first"})
    claim: bool = True


def _act(name: str, life: Life) -> Life:
    action = next(a for a in lifetime.MODEL.actions if a.name == name)
    return action.apply(life) if action.enabled(life) else life


def _starts(who: str) -> Action[Typed]:
    return Action(
        f"type_{who}",
        lambda s: s.life.state in UP and who not in s.running,
        lambda s: replace(s, running=s.running | {who}, life=_act("join", s.life)),
    )


def _exits(who: str, *, ends_the_session: bool) -> Action[Typed]:
    def apply(s: Typed) -> Typed:
        leaves = s.life.others > 0 and not ends_the_session
        life = _act("leave", s.life) if leaves else _act("end", replace(s.life, others=0))
        return replace(s, running=s.running - {who}, life=life, claim=s.claim and life.state in UP)

    return Action(f"exit_{who}", lambda s: who in s.running, apply)


def _typed(*, ends_the_session: bool) -> Model[Typed]:
    people = ("first", "second")
    return Model(
        init=Typed(),
        actions=[
            _starts("second"),
            Action("over", lambda s: not s.running, lambda s: s),  # not a deadlock
            *[_exits(w, ends_the_session=ends_the_session) for w in people],
        ],
        invariants={
            "a process that runs keeps its session and claim": lambda s: (
                not s.running or (s.life.state in UP and s.claim)
            ),
        },
    )


def test_the_exit_of_one_of_two_processes_ends_and_frees_nothing() -> None:
    result = check(_typed(ends_the_session=False))
    assert result.ok, result


def test_an_end_on_any_exit_would_take_the_claim_of_the_other() -> None:
    result = check(_typed(ends_the_session=True))
    assert not result.ok


def test_a_second_process_stops_the_end_until_it_leaves() -> None:
    machine = Machine(lifetime.MODEL, MemoryStore(Life(IDLE, transcript=True)))
    machine.apply("join")

    with pytest.raises(Refused):
        machine.apply("end")
    machine.apply("leave")
    assert machine.apply("end").state == ENDED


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
