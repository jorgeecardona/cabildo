"""The states of one process in the session host's table (LIFE-1).

The host decides every change from what it does or sees itself: it started or adopted the
process, it hung the terminal up, or the terminal closed. ``MODEL`` is checked in
``tests/models/test_model_host_process.py`` and ``host.Host`` runs it with
``musil.machine.Machine``. This module imports ``musil`` at the top: import it inside a
function (REL-13).
"""

from __future__ import annotations

from musil import Action, Model

ABSENT = "absent"  # not in the table
HOSTED = "hosted"  # the host has its terminal
HUNG_UP = "hung_up"  # the host sent SIGHUP and waits for the exit
ENDED = "ended"  # the terminal closed; the entry is being removed

_HAS_TERMINAL = (HOSTED, HUNG_UP)


def _action(name: str, sources: tuple[str, ...], target: str) -> Action[str]:
    return Action(name, lambda s: s in sources, lambda _s: target)


MODEL: Model[str] = Model(
    init=ABSENT,
    actions=[
        # ``start`` and ``adopt``. An ENDED entry may still be in the table when the pid is reused.
        _action("host", (ABSENT, ENDED), HOSTED),
        _action("hang_up", _HAS_TERMINAL, HUNG_UP),
        _action("exit", _HAS_TERMINAL, ENDED),
    ],
    edge_invariants={
        "one process has one terminal in the host": lambda before, name, _after: (
            name != "host" or before not in _HAS_TERMINAL
        ),
        "an entry ends only when its terminal closed": lambda before, name, after: (
            before == ENDED or after != ENDED or name == "exit"
        ),
    },
)
