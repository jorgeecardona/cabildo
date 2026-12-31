"""The lifetime of one conversation: its sessions, one after another (LIFE-1).

A **conversation** is the transcript on disk, and can be resumed. A **session** is one period
when its agent is up, with a start and an end. A resume starts a new session of the same
conversation. A conversation never has two sessions at once (P-6). cabildo refuses a second resume that it
makes itself. It cannot stop a ``claude --resume`` that a person types, so it records it:
``others`` above 0 is an observed violation of P-6, not a forbidden state.

A session can fail (LIFE-3). ``start_failed``, ``crashed`` and ``lost`` say how a session
ended; there is no session in them. ``stuck`` is a flag on a session that is up: cabildo
reports it and changes nothing else, so no action of cabildo ends a process. Two failed starts
in a row set ``do_not_resume``.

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
# how a session ended, when it did not end on purpose (LIFE-3)
START_FAILED = "start_failed"  # the process exited before any hook
CRASHED = "crashed"  # cabildo saw the process exit, with no SessionEnd hook
LOST = "lost"  # the process was gone when cabildo looked, as after a power loss
UP = (STARTING, IDLE, WORKING, WAITING)  # there is a session
DOWN = (ENDED, START_FAILED, CRASHED, LOST)  # the last session is over
MAX_FAILED_STARTS = 2  # failed starts in a row, then cabildo does not resume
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
    stuck: bool = False  # up, with no sign of progress: reported, never killed
    failed_starts: int = 0  # in a row


def _up(s: Life) -> bool:
    return s.state in UP


def _resumable(s: Life) -> bool:
    return s.transcript and s.state not in UP


def _in_session(name: str, state: str, *, transcript: bool = False) -> Action[Life]:
    """A hook of the session: it is alive, so ``stuck`` and the failed starts are over."""
    return Action(
        name,
        _up,
        lambda s: replace(
            s, state=state, transcript=s.transcript or transcript, stuck=False, failed_starts=0
        ),
    )


def _over(s: Life, state: str, *, failed_starts: int = 0) -> Life:
    return replace(
        s,
        state=state,
        holds_role=False,
        stuck=False,
        failed_starts=failed_starts,
        do_not_resume=s.do_not_resume or failed_starts >= MAX_FAILED_STARTS,
    )


def _alone(s: Life) -> bool:
    return _up(s) and s.others == 0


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
        lambda s: _resumable(s) and not s.do_not_resume and s.failed_starts < MAX_FAILED_STARTS,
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
    # the only process exited on purpose: SessionEnd ran, or it was told to stop
    Action("end", _alone, lambda s: _over(s, ENDED)),
    # it exited before any hook: the start failed
    Action(
        "fail_start",
        lambda s: _alone(s) and s.state == STARTING,
        lambda s: _over(s, START_FAILED, failed_starts=min(s.failed_starts + 1, MAX_FAILED_STARTS)),
    ),
    Action("crash", lambda s: _alone(s) and s.state != STARTING, lambda s: _over(s, CRASHED)),
    Action("lose", _alone, lambda s: _over(s, LOST)),
    # no hook for too long: at the start, in a turn, or at a prompt. Only a report
    Action(
        "stall",
        lambda s: s.state in (STARTING, WORKING, WAITING) and not s.stuck,
        lambda s: replace(s, stuck=True),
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


def _a_stall_only_marks(before: Life, name: str, after: Life) -> bool:
    return name != "stall" or after == replace(before, stuck=True)


def _no_resume_after_failed_starts(before: Life, name: str, _after: Life) -> bool:
    return name != "keep_resume" or before.failed_starts < MAX_FAILED_STARTS


_INVARIANTS: dict[str, Callable[[Life], bool]] = {
    "no role without a session": lambda s: _up(s) or not s.holds_role,
    "no second process without a session": lambda s: _up(s) or not s.others,
    "only a session that is up is stuck": lambda s: _up(s) or not s.stuck,
}

MODEL: Model[Life] = Model(
    init=Life(),
    actions=_ACTIONS,
    invariants=_INVARIANTS,
    edge_invariants={
        "a session begins with a start or a resume": _only_a_start_brings_it_up,
        "a stuck session is only reported": _a_stall_only_marks,
        "no resume after failed starts in a row": _no_resume_after_failed_starts,
    },
)
