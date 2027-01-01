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

A session also holds properties that its role gives it while it is up (LIFE-5): the seat, the
permission mode, the claims and who may end it. ``role_model`` is the model of those.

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


# --- the properties a role gives a live session (LIFE-5) --------------------------------------

# Permission modes, narrowest first. NONE is the person's own default (no ``--permission-mode``).
NONE, PLAN, ACCEPT, AUTO, BYPASS = range(5)
MODE_NAMES = {PLAN: "plan", ACCEPT: "acceptEdits", AUTO: "auto"}  # the words of ``claude``
MAX_CLAIMS = 2  # a bound, so that the model has a finite number of states


@dataclass(frozen=True, slots=True)
class RoleLife:
    """What the role gives one session, and what the session has.

    ``role_mode`` is what the config gives the role now. ``given`` is what cabildo started the
    session with and ``mode`` is what it runs with. They differ only after a person changed
    the mode inside the session (``operator_set``, as with Shift+Tab).
    """

    role_mode: int = NONE
    up: bool = False
    given: int = NONE
    mode: int = NONE
    operator_set: bool = False
    holds: bool = False  # the session holds the seat of its role
    others: int = 0  # other live sessions that hold the seat
    claims: int = 0
    by_agent: bool = False  # another agent created it, so that agent may end it (LIFE-2)


def _start(s: RoleLife, *, seat: bool) -> RoleLife:
    """A start: the role gives the mode, and no other source does."""
    given = s.role_mode if seat else NONE
    return replace(s, up=True, given=given, mode=given, operator_set=False, holds=seat)


def _over_role(s: RoleLife) -> RoleLife:
    return replace(s, up=False, given=NONE, mode=NONE, operator_set=False, holds=False, claims=0)


def role_model(limit: int, crowd: int = 2) -> Model[RoleLife]:
    """The model of a role with ``max = limit`` (0: no limit) and the sessions that hold it.

    ``crowd`` bounds the other holders that the check explores when there is no limit.
    Not modelled: which file a hook check allows (that is a path, not a state), the wording
    of a prompt, and the person's own keys: a person may change the mode in the session.
    """

    def free(s: RoleLife) -> bool:
        return limit == 0 or s.others + s.holds < limit

    actions: list[Action[RoleLife]] = [
        # the operator edits the config; ``bypassPermissions`` is never kept (ROLES-16)
        *(
            Action(
                f"config_{mode}",
                lambda _s: True,
                lambda s, m=mode: replace(s, role_mode=NONE if m == BYPASS else m),
            )
            for mode in range(BYPASS + 1)
        ),
        Action(
            "start",
            lambda s: not s.up and free(s),
            lambda s: _start(s, seat=True),
        ),
        # the caller of ``sibling_start`` asks for a mode of its own: the role's wins
        *(
            Action(
                f"start_asking_{mode}",
                lambda s: not s.up and free(s),
                lambda s: _start(s, seat=True),
            )
            for mode in range(BYPASS + 1)
        ),
        Action("start_without_role", lambda s: not s.up, lambda s: _start(s, seat=False)),
        # a person presses Shift+Tab in the session
        *(
            Action(
                f"person_sets_{mode}",
                lambda s: s.up,
                lambda s, m=mode: replace(s, mode=m, operator_set=True),
            )
            for mode in MODE_NAMES
        ),
        # the agent asks to change its own mode: the guard refuses, nothing changes
        *(Action(f"agent_asks_{mode}", lambda s: s.up, lambda s: s) for mode in range(BYPASS + 1)),
        Action(
            "claim",
            lambda s: s.up and s.claims < MAX_CLAIMS,
            lambda s: replace(s, claims=s.claims + 1),
        ),
        Action("release_claim", lambda s: s.claims > 0, lambda s: replace(s, claims=s.claims - 1)),
        Action("end", lambda s: s.up, _over_role),
        # only the creator or the operator ends it; any other agent is refused and changes nothing
        Action("creator_stops", lambda s: s.up and s.by_agent, _over_role),
        Action("stranger_stops", lambda s: s.up, lambda s: s),
        Action("made_by_agent", lambda s: not s.up, lambda s: replace(s, by_agent=True)),
        Action("made_by_operator", lambda s: not s.up, lambda s: replace(s, by_agent=False)),
        Action(
            "other_takes",
            lambda s: free(s) and s.others < max(limit, crowd),
            lambda s: replace(s, others=s.others + 1),
        ),
        Action("other_leaves", lambda s: s.others > 0, lambda s: replace(s, others=s.others - 1)),
    ]

    def only_a_person_changes_the_mode(before: RoleLife, name: str, after: RoleLife) -> bool:
        return not (before.up and after.up) or (
            before.mode == after.mode or name.startswith("person_sets_")
        )

    def a_start_gives_the_mode_of_the_role(before: RoleLife, name: str, after: RoleLife) -> bool:
        if not name.startswith("start"):
            return True
        want = before.role_mode if after.holds else NONE
        return after.given == want and after.mode == want

    def a_config_change_leaves_a_live_session(before: RoleLife, name: str, after: RoleLife) -> bool:
        return not name.startswith("config_") or (
            (after.up, after.given, after.mode, after.holds)
            == (before.up, before.given, before.mode, before.holds)
        )

    def only_the_creator_or_the_operator_ends(before: RoleLife, name: str, after: RoleLife) -> bool:
        return not (before.up and not after.up) or name in ("end", "creator_stops")

    return Model(
        init=RoleLife(),
        actions=actions,
        invariants={
            "at most max sessions hold the seat": lambda s: (
                limit == 0 or s.others + s.holds <= limit
            ),
            "no seat, no mode and no claim without a session": lambda s: (
                s.up or (not s.holds and not s.claims and s.mode == NONE)
            ),
            "no session runs without a prompt for every tool": lambda s: (
                s.mode != BYPASS and s.role_mode != BYPASS
            ),
            "a session runs with the mode its role gave, unless a person changed it": lambda s: (
                not s.up or s.operator_set or s.mode == s.given
            ),
        },
        edge_invariants={
            "only a person changes the mode of a live session": only_a_person_changes_the_mode,
            "a start gives the mode of the role, whatever the caller asked": (
                a_start_gives_the_mode_of_the_role
            ),
            "a change of the config leaves a live session as it is": (
                a_config_change_leaves_a_live_session
            ),
            "only the creator or the operator ends a session": only_the_creator_or_the_operator_ends,
        },
    )
