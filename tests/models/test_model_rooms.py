"""Model check of the scope of a room that ``cabildo.rooms`` runs."""

from __future__ import annotations

from musil import check

from cabildo import rooms


def test_room_scope_model_holds():
    result = check(rooms.MODEL)
    assert result.ok, f"{result.invariant}: {[step.action for step in result.trace]}"
    assert result.states_explored == 5  # none, local and shared, each with or without own posts
