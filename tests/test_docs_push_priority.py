"""A push that changes only documents is queued with low priority, so it never waits in front
of a push of code (REL-16).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from cabildo import mcp_server, store


def _git(where: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
    )


@pytest.fixture
def clone(home, tmp_path, monkeypatch) -> Path:
    origin, where = tmp_path / "origin", tmp_path / "clone"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _git(origin, "commit", "-q", "--allow-empty", "-m", "first")
    subprocess.run(["git", "clone", "-q", str(origin), str(where)], check=True)
    with store.connect() as conn:
        store.register_session(
            conn, "me", cwd=str(where), project=str(where), project_name="p", claude_pid=1
        )
    monkeypatch.setattr(mcp_server, "_me", lambda conn: "me")
    return where


def _commit(where: Path, *files: str) -> None:
    for name in files:
        path = where / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n")
    _git(where, "add", *files)
    _git(where, "commit", "-q", "-m", "change")


def _priority(where: Path, **params) -> int:
    asked = mcp_server.request("push", {"cwd": str(where), **params})
    with store.connect() as conn:
        found = store.get_intent(conn, asked["intent_id"])
    assert found
    return found["priority"]


def test_a_push_of_documents_is_low(clone) -> None:
    _commit(clone, "product/needs/a.yaml", "docs/a.md", "README.md")

    assert _priority(clone) == store.Priority.LOW


def test_a_push_with_code_is_normal(clone) -> None:
    _commit(clone, "docs/a.md", "src/a.py")

    assert _priority(clone) == store.Priority.NORMAL


def test_the_priority_that_was_asked_for_wins(clone) -> None:
    _commit(clone, "docs/a.md")

    assert _priority(clone, priority="normal") == store.Priority.NORMAL


def test_a_push_that_cannot_be_read_is_normal(clone, tmp_path) -> None:
    assert _priority(tmp_path) == store.Priority.NORMAL
