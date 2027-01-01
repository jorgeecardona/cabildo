"""Model check of what a role gives a live session (LIFE-5).

The properties: a session runs with the permission mode its role gave it, and only a person
changes it; no session runs without a prompt for every tool; at most ``max`` sessions hold the
seat; claims and the seat end with the session; only the creator or the operator ends it.
The last tests run the real code on the same cases.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

pytest.importorskip("musil")  # Python >=3.12
from musil import Action, check

from cabildo import config, lifetime, start_command
from cabildo.lifetime import AUTO, BYPASS, MODE_NAMES, NONE, RoleLife


@pytest.mark.parametrize("limit", [0, 1, 2])
def test_every_reachable_state_holds_the_invariants(limit: int) -> None:
    result = check(lifetime.role_model(limit))
    assert result.ok, result


def _asking(action: Action[RoleLife]) -> Action[RoleLife]:
    """``start_asking_<m>`` as a bug would write it: the caller's mode wins."""
    asked = int(action.name.rsplit("_", 1)[1])
    return Action(
        action.name,
        action.enabled,
        lambda s: replace(lifetime._start(s, seat=True), given=asked, mode=asked),
    )


def test_a_start_that_takes_the_mode_the_caller_asked_for_is_caught() -> None:
    model = lifetime.role_model(1)
    leaky = [_asking(a) if a.name.startswith("start_asking_") else a for a in model.actions]

    assert not check(replace(model, actions=leaky)).ok


def test_an_agent_that_changes_its_own_mode_is_caught() -> None:
    model = lifetime.role_model(1)
    leaky = [
        Action(a.name, a.enabled, lambda s: replace(s, mode=AUTO))
        if a.name == "agent_asks_3"
        else a
        for a in model.actions
    ]

    assert not check(replace(model, actions=leaky)).ok


def test_a_role_that_allows_bypass_is_caught() -> None:
    model = lifetime.role_model(1)
    leaky = [
        Action(a.name, a.enabled, lambda s: replace(s, role_mode=BYPASS))
        if a.name == "config_4"
        else a
        for a in model.actions
    ]

    assert not check(replace(model, actions=leaky)).ok


@pytest.mark.parametrize("word", ["bypassPermissions", "bypass", "", "a b"])
def test_the_config_keeps_no_mode_that_skips_prompts(monkeypatch, word: str) -> None:
    """The model says ``config_bypass`` leaves the role with no mode (NONE)."""
    monkeypatch.setattr(config, "get", lambda *a, **k: {"dev": {"permission_mode": word}})

    assert config.role_specs()["dev"].permission_mode == ""


@pytest.mark.parametrize("mode", list(MODE_NAMES))
def test_the_config_keeps_the_modes_the_model_has(monkeypatch, mode: int) -> None:
    monkeypatch.setattr(
        config, "get", lambda *a, **k: {"dev": {"permission_mode": MODE_NAMES[mode]}}
    )

    assert config.role_specs()["dev"].permission_mode == MODE_NAMES[mode]


@pytest.mark.parametrize("asked", ["", "plan", "acceptEdits", "auto", "bypassPermissions"])
@pytest.mark.parametrize("given", list(MODE_NAMES.values()))
def test_a_caller_never_changes_the_mode_of_the_role(home, given: str, asked: str) -> None:
    command = ["claude", *(["--permission-mode", asked] if asked else [])]

    out = start_command.command(command, role_mode=given)

    assert out.count("--permission-mode") == 1
    assert out[out.index("--permission-mode") + 1] == given


def test_the_model_starts_with_no_session() -> None:
    assert lifetime.role_model(1).init == RoleLife()
    assert NONE == 0
