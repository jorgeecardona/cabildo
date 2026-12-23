"""A claim is taken and released only through the actions of ``cabildo.claims`` (MACHINE-1)."""

from __future__ import annotations

import time

from cabildo import claims, store


def _row(conn, session: str) -> claims.ClaimRow:
    return claims.ClaimRow(conn, "push:repo", session, now=time.time(), ttl_seconds=60)


def test_two_sessions_that_both_read_free_do_not_both_get_the_claim(conn):
    other = store.connect()
    first, second = _row(conn, "s1"), _row(other, "s2")
    assert first.load() == claims.FREE
    assert second.load() == claims.FREE

    assert first.compare_and_set(claims.FREE, claims.MINE)
    assert not second.compare_and_set(claims.FREE, claims.MINE)

    assert first.load() == claims.MINE
    assert second.load() == claims.OTHER
    other.close()
