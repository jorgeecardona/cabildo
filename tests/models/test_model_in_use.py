"""Model check of the row of one conversation in the list of sessions in use (SWITCH-20)."""

from __future__ import annotations

from musil import check

from cabildo import in_use_model


def test_in_use_row_model_holds():
    result = check(in_use_model.MODEL)
    assert result.ok, f"{result.invariant}: {[step.action for step in result.trace]}"
