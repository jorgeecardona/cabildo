"""The claim machine that ``cabildo.claims`` runs, and the end of its holder (LIFE-1)."""

from __future__ import annotations

import pytest

pytest.importorskip("musil")  # Python >=3.12
from musil import check

from cabildo import claims, lifetime_store, store


def test_the_claim_model_holds() -> None:
    result = check(claims.MODEL)
    assert result.ok, result


def _claim(conn, session: str) -> bool:
    result = store.acquire_claim(
        conn,
        resource="file:a",
        holder_session=session,
        holder_handle=None,
        project=None,
        ttl_seconds=600,
        note=None,
    )
    return bool(result["ok"])


def test_the_end_of_a_session_frees_its_claims(conn) -> None:
    lifetime_store.apply(conn, "one", "start")
    assert _claim(conn, "one")

    lifetime_store.exited(conn, "one", 0)

    assert _claim(conn, "two")
