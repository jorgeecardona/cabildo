"""Model check of the grant statuses that ``cabildo.grants`` runs."""

from __future__ import annotations

from musil import check

from cabildo import grants


def test_grant_model_holds():
    result = check(grants.MODEL)
    assert result.ok, f"{result.invariant}: {[step.action for step in result.trace]}"
    assert result.states_explored == 5  # none, requested, granted, denied, revoked
