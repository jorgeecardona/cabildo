"""When the daemon may wake a conversation: resume it so that it reads a message (LIFE-1).

``MODEL`` is built for one ``[wake] max_per_hour`` and checked in
``tests/models/test_model_wake.py``. ``actions.wake`` runs ``wake`` with
``musil.machine.Machine``. This module imports ``musil`` at the top: import it inside a
function (REL-13).
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from musil import Action, Model


@dataclass(frozen=True, slots=True)
class Wake:
    """One conversation, as a request to wake it sees it."""

    up: bool = False  # a process runs it
    do_not_resume: bool = False  # it was ended on purpose
    used: int = 0  # wakes of it in the last hour


def model(limit: int) -> Model[Wake]:
    """The model for ``max_per_hour = limit`` (0 turns wake off)."""
    return Model(
        init=Wake(),
        # Ended on purpose, or wake is off: nothing more happens, which is allowed.
        terminal=lambda s: not s.up and s.used == 0 and (s.do_not_resume or limit == 0),
        actions=[
            Action(
                "wake",
                lambda s: not s.up and not s.do_not_resume and s.used < limit,
                lambda s: replace(s, up=True, used=s.used + 1),
            ),
            Action("session_ends", lambda s: s.up, lambda s: replace(s, up=False)),
            Action(
                "ended_on_purpose",
                lambda s: not s.do_not_resume,
                lambda s: replace(s, do_not_resume=True),
            ),
            Action("hour_passes", lambda s: s.used > 0, lambda s: replace(s, used=s.used - 1)),
        ],
        invariants={"at most max_per_hour wakes": lambda s: s.used <= limit},
        edge_invariants={
            "a running conversation is not woken": lambda before, name, _after: (
                name != "wake" or not before.up
            ),
            "a conversation ended on purpose is not woken": lambda before, name, _after: (
                name != "wake" or not before.do_not_resume
            ),
        },
    )
