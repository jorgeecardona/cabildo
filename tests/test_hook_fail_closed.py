"""The PreToolUse hook denies ``git push`` when it errors, and lets other tools through."""

from __future__ import annotations

import io
import json
import sqlite3
import sys

import pytest

from cabildo import store
from cabildo.hooks import cli


def _run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], event: dict) -> str:
    """Run ``cabildo-hook pre_tool_use`` with a locked database; return its stdout."""

    def locked(*_args: object, **_kwargs: object) -> None:
        msg = "database is locked"
        raise sqlite3.OperationalError(msg)

    monkeypatch.setattr(store, "connect", locked)
    monkeypatch.setattr(sys, "argv", ["cabildo-hook", "pre_tool_use"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    cli.main()
    return capsys.readouterr().out


def _bash(command: str) -> dict:
    return {
        "session_id": "s" * 8,
        "tool_name": "Bash",
        "tool_input": {"command": command},
    }


@pytest.mark.parametrize(
    "command",
    ["git push", "git push origin main", "cd x && git push", "git -C repo push origin HEAD"],
)
def test_push_is_denied_when_the_database_is_locked(monkeypatch, capsys, command):
    out = json.loads(_run(monkeypatch, capsys, _bash(command)))
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert "database is locked" in hso["permissionDecisionReason"]


@pytest.mark.parametrize("command", ["git status", "git stash push -m wip", "ls"])
def test_other_bash_commands_pass_when_the_database_is_locked(monkeypatch, capsys, command):
    assert _run(monkeypatch, capsys, _bash(command)) == ""


def test_other_tools_pass_when_the_database_is_locked(monkeypatch, capsys):
    event = {"session_id": "s" * 8, "tool_name": "Edit", "tool_input": {"file_path": "x"}}
    assert _run(monkeypatch, capsys, event) == ""


def test_other_events_stay_fail_open(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["cabildo-hook", "post_tool_use"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_bash("git push"))))

    def boom(*_a: object, **_k: object) -> None:
        msg = "boom"
        raise RuntimeError(msg)

    monkeypatch.setattr(store, "connect", boom)
    cli.main()
    assert capsys.readouterr().out == ""
