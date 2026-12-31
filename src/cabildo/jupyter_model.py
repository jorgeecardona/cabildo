"""The states of one Jupyter runner (LIFE-1).

``MODEL`` is checked in ``tests/models/test_model_jupyter_runner.py``. ``cabildo.jupyter`` runs
``start``, ``autostart``, ``pause``, ``resume`` and ``stop`` with ``musil.machine.Machine``;
``exit`` is what it sees when the process is gone. This module imports ``musil`` at the top:
import it inside a function (REL-13).
"""

from __future__ import annotations

from musil import Action, Model

OFF = "off"  # no process: never started, or it ended by itself
STOPPED = "stopped"  # a person or an agent stopped it: the daemon leaves it
UP = "up"  # the process runs, whether or not it answers yet
PAUSED = "paused"  # stopped with SIGSTOP: it keeps its memory


def _action(name: str, sources: tuple[str, ...], target: str) -> Action[str]:
    return Action(name, lambda s: s in sources, lambda _s: target)


MODEL: Model[str] = Model(
    init=OFF,
    actions=[
        _action("start", (OFF, STOPPED), UP),  # a person or an agent
        _action("autostart", (OFF,), UP),  # the daemon, for ``autostart = true``
        _action("pause", (UP,), PAUSED),  # on request, or the daemon over ``memory_max``
        _action("resume", (PAUSED,), UP),  # on request only
        _action("exit", (UP, PAUSED), OFF),
        _action("stop", (OFF, STOPPED, UP, PAUSED), STOPPED),
    ],
    edge_invariants={
        "one server for each runner": lambda before, name, _after: (
            name not in ("start", "autostart") or before not in (UP, PAUSED)
        ),
        "the daemon does not start a runner that was stopped": lambda before, name, _after: (
            name != "autostart" or before != STOPPED
        ),
        "a paused runner runs again only on request": lambda before, name, after: (
            before != PAUSED or after != UP or name == "resume"
        ),
    },
)
