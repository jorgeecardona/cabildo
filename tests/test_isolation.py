"""A test that asks for no fixture still gets its own bus."""

from __future__ import annotations

from pathlib import Path

from cabildo import store


def test_the_bus_is_temporary_by_default(tmp_path: Path) -> None:
    assert store.db_path() == tmp_path / "chat.db"
