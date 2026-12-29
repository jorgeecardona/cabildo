"""The row of one conversation in ``in_use`` (SWITCH-20), for ``musil.check``.

Apart from ``in_use``, which the daemon imports: an old musil must not stop it.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from musil import Action, Model


@dataclass(frozen=True)
class RowState:
    """One conversation: ``row`` is its row in ``in_use``, ``alive`` whether a process runs it."""

    row: str = "none"  # none | listed | ended
    alive: bool = True


MODEL: Model[RowState] = Model(
    init=RowState(),
    actions=[
        # The daemon sees it run. An ``ended`` row stays ended while the same process lives.
        Action("see", lambda s: s.alive and s.row == "none", lambda s: replace(s, row="listed")),
        Action("end_on_purpose", lambda s: s.alive, lambda s: replace(s, row="ended")),
        # No turn for IDLE_DAYS.
        Action(
            "go_idle", lambda s: s.alive and s.row == "listed", lambda s: replace(s, row="none")
        ),
        # Shutdown, power loss, crash, daemon restart, a closed terminal.
        Action("die", lambda s: s.alive, lambda s: replace(s, alive=False)),
        Action(
            "resume",
            lambda s: s.row == "listed" and not s.alive,
            lambda s: replace(s, alive=True),
        ),
    ],
    terminal=lambda s: not s.alive and s.row != "listed",
    edge_invariants={
        "one process per conversation": lambda before, name, _after: (
            name != "resume" or not before.alive
        ),
        "a process that goes away stays listed": lambda before, name, after: (
            name != "die" or after.row == before.row
        ),
        "a session ended on purpose is not resumed": lambda before, name, _after: (
            name != "resume" or before.row != "ended"
        ),
    },
)
