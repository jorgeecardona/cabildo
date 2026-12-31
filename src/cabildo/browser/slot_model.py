"""The place of one project's browser server at the native messaging host (LIFE-1, BROWSER-8).

The host decides from the connections it sees: a server connected, or its socket closed.
``MODEL`` is checked in ``tests/models/test_model_browser_slot.py`` and ``chrome_host.Host``
runs it with ``musil.machine.Machine``. This module imports ``musil`` at the top: import it
inside a function (REL-13).
"""

from __future__ import annotations

from musil import Action, Model

FREE = "free"  # no server of the project is connected
HELD = "held"  # one is; with an extension for one server, a server of any project


def _action(name: str, sources: tuple[str, ...], target: str) -> Action[str]:
    return Action(name, lambda s: s in sources, lambda _s: target)


MODEL: Model[str] = Model(
    init=FREE,
    actions=[_action("connect", (FREE,), HELD), _action("leave", (HELD,), FREE)],
    edge_invariants={
        "one browser server for each project": lambda before, name, _after: (
            name != "connect" or before != HELD
        ),
    },
)
