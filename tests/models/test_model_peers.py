"""Model check of the record of one paired laptop that ``cabildo.pair`` runs."""

from __future__ import annotations

from musil import check

from cabildo import pair


def test_peer_record_model_holds():
    result = check(pair.PEER_MODEL)
    assert result.ok, f"{result.invariant}: {[step.action for step in result.trace]}"
    assert result.states_explored == 4  # none, pending, stale, saved


def test_pin_window_model_holds():
    result = check(pair.WINDOW_MODEL)
    assert result.ok, f"{result.invariant}: {[step.action for step in result.trace]}"
    assert result.states_explored == pair.MAX_TRIES + 4  # open with 0 to 4 fails, four ends
