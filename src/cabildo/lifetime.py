"""The lifetime of one conversation: its sessions, one after another (LIFE-1).

A **conversation** is the transcript on disk, and can be resumed. A **session** is one period
when its agent is up, with a start and an end. A resume starts a new session of the same
conversation. A conversation never has two sessions at once (P-6). cabildo refuses a second resume that it
makes itself. It cannot stop a ``claude --resume`` that a person types, so it records it:
``others`` above 0 is an observed violation of P-6, not a forbidden state.

cabildo decides every change from what it observes: the session host, the hooks and the
process table (P-7). The model of a session may only ask for one.

``MODEL`` lists the changes that are allowed. ``musil.machine.Machine`` runs the same actions
on the stored row, so an action that is not enabled raises ``musil.machine.Refused``. This
module imports ``musil`` at the top: import it inside a function, so that a wrong ``musil``
stops only what uses it (REL-13).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

from musil import Action, Model

NEW = "new"  # cabildo has seen no session of it
STARTING = "starting"  # the process runs, no hook has reported yet
IDLE = "idle"
WORKING = "working"  # in a turn
WAITING = "waiting"  # at a prompt that only a person answers
ENDED = "ended"
UP = (STARTING, IDLE, WORKING, WAITING)  # there is a session
MAX_OTHERS = 8  # a bound, so that the model has a finite number of states


@dataclass(frozen=True, slots=True)
class Life:
    """One conversation and its current session, or its last one.

    ``do_not_resume`` is separate from ``ENDED``: a session can end and be started again by
    cabildo, or end and stay ended until a person asks.
    """

    state: str = NEW
    transcript: bool = False  # the file is on disk, so a resume has something to load
    holds_role: bool = False
    do_not_resume: bool = False
    others: int = 0  # processes that run the conversation beyond the first


def _up(s: Life) -> bool:
    return s.state in UP


def _resumable(s: Life) -> bool:
    return s.transcript and s.state not in UP


def _in_session(name: str, state: str, *, transcript: bool = False) -> Action[Life]:
    return Action(
        name,
        _up,
        lambda s: replace(s, state=state, transcript=s.transcript or transcript),
    )


_ACTIONS: list[Action[Life]] = [
    Action(
        "start",
        lambda s: s.state == NEW and not s.transcript,
        lambda s: replace(s, state=STARTING),
    ),
    # a person asks: it also lifts do_not_resume
    Action("resume", _resumable, lambda s: replace(s, state=STARTING, do_not_resume=False)),
    # cabildo starts it again by itself
    Action(
        "keep_resume",
        lambda s: _resumable(s) and not s.do_not_resume,
        lambda s: replace(s, state=STARTING),
    ),
    _in_session("prompt", WORKING, transcript=True),  # UserPromptSubmit
    _in_session("rest", IDLE),  # SessionStart, Stop
    _in_session("wait", WAITING),  # a permission prompt or a question is on screen
    # observed: a second process runs the conversation
    Action(
        "join",
        lambda s: _up(s) and s.others < MAX_OTHERS,
        lambda s: replace(s, others=s.others + 1),
    ),
    # one of several processes exited: the session stays, with its role and claims
    Action("leave", lambda s: s.others > 0, lambda s: replace(s, others=s.others - 1)),
    # the only process exited: the host saw it, the SessionEnd hook ran, or it is gone
    Action(
        "end",
        lambda s: _up(s) and s.others == 0,
        lambda s: replace(s, state=ENDED, holds_role=False),
    ),
    Action("stop_resuming", lambda _s: True, lambda s: replace(s, do_not_resume=True)),
    Action(
        "take_role",
        lambda s: _up(s) and not s.holds_role,
        lambda s: replace(s, holds_role=True),
    ),
    Action("release_role", lambda s: s.holds_role, lambda s: replace(s, holds_role=False)),
]

_STARTS = ("start", "resume", "keep_resume")


def _only_a_start_brings_it_up(before: Life, name: str, after: Life) -> bool:
    return (_up(after) and not _up(before)) == (name in _STARTS)


_INVARIANTS: dict[str, Callable[[Life], bool]] = {
    "no role without a session": lambda s: _up(s) or not s.holds_role,
    "no second process without a session": lambda s: _up(s) or not s.others,
}

MODEL: Model[Life] = Model(
    init=Life(),
    actions=_ACTIONS,
    invariants=_INVARIANTS,
    edge_invariants={"a session begins with a start or a resume": _only_a_start_brings_it_up},
)
