"""Model check of the statuses of one intent row that ``cabildo.intents`` runs."""

from __future__ import annotations

from musil import check

from cabildo import intents


def test_intent_row_model_holds():
    result = check(intents.MODEL)
    assert result.ok, f"{result.invariant}: {[step.action for step in result.trace]}"
    # pending with each flag on or off, running, and the six ends
    assert result.states_explored == 4 + 1 + len(intents.ENDED)
