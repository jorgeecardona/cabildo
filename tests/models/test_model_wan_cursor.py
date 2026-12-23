"""Model-driven check of WAN sync convergence across a peer reset.

wan.py pulls a peer's messages with id greater than a per-peer cursor. If the
cursor is keyed only by address (host:port) and the peer's DB restarts from id 1
(a box reinstalled at the same IP, an SSH forward re-pointed), the local cursor
sits above the peer's new ids forever, so no new message ever syncs -- a silent
liveness failure (review finding #2).

The peer's generation is modeled as `node` (a DB reset mints a new one, which
handle_pull already returns). "Caught up" means the local has consumed the
peer's current generation. Under fair sync:
  * address-keyed cursor -- stalls after a reset, never catches up again.
  * node-keyed cursor -- notices the new generation, resets the cursor, reconverges.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

pytest.importorskip("musil")  # dev-only, needs Python >=3.12
from musil import Action, Model, check, check_liveness

from cabildo import wan
from cabildo.wan import Sync


def caught_up(s: Sync) -> bool:
    """The local has consumed the peer's current generation."""
    return s.known == s.node and s.cursor >= s.count


def _sync_buggy(s: Sync) -> Sync:
    # Address-keyed: pull ids above the cursor, ignoring the peer's generation.
    return replace(s, cursor=max(s.cursor, s.count))


def _buggy_model() -> Model[Sync]:
    """``wan.CURSOR_MODEL`` with the sync that ignores the node id."""
    actions = [a for a in wan.CURSOR_MODEL.actions if a.name != "sync"]
    return Model(init=Sync(), actions=[*actions, Action("sync", lambda _s: True, _sync_buggy)])


def test_address_keyed_cursor_stalls_after_a_peer_reset():
    result = check_liveness(_buggy_model(), goal=caught_up, everywhere=True, fair=["sync"])
    assert not result.ok


def test_node_keyed_cursor_reconverges_after_a_reset():
    result = check_liveness(wan.CURSOR_MODEL, goal=caught_up, everywhere=True, fair=["sync"])
    assert result.ok, getattr(result, "kind", None)


def test_the_cursor_model_holds():
    result = check(wan.CURSOR_MODEL)
    assert result.ok, f"{result.invariant}: {[step.action for step in result.trace]}"
