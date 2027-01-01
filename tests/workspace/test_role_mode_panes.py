"""ROLES-16: a pane that runs Claude itself (owner is not "host") gets the role's mode too."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("musil")  # Python >=3.12

from tests.conftest import make_session
from tests.test_siblings import agent  # noqa: F401

from cabildo import config, sessions_ops, start_command, store
from cabildo import mcp_server as srv
from cabildo.workspace import launch, routing, sessions


def mode_of(command) -> str:
    command = list(command)
    return command[command.index("--permission-mode") + 1] if "--permission-mode" in command else ""


@pytest.fixture
def roles(monkeypatch):
    holder: dict = {}
    real = config.get
    monkeypatch.setattr(
        config,
        "get",
        lambda cwd=None, *path, **kw: (
            holder["roles"]
            if path == ("roles",)
            else holder["spawn"]
            if path == ("spawn", "permission_mode") and "spawn" in holder
            else real(cwd, *path, **kw)
        ),
    )
    return holder


@pytest.fixture
def row(monkeypatch, tmp_path):
    monkeypatch.setattr(sessions, "project_dirs", lambda _here: [tmp_path])
    head = SimpleNamespace(session_id="conv-1", path=tmp_path / "conv-1.jsonl")
    return SimpleNamespace(
        resumable=head, head=head, chain=[head], ids=("conv-1",), meta=SimpleNamespace(group="")
    )


def route(row, tmp_path, cfg):
    found = routing.route(row, str(tmp_path), None, True, list, cfg, "claude")
    assert found is not None
    return found.command


def test_a_resumed_pane_uses_the_mode_of_the_role_the_conversation_holds(
    home, conn, roles, row, tmp_path
):
    roles["roles"] = {"dev": {"permission_mode": "auto"}}
    make_session(conn, "conv-1")
    store.set_role(conn, "conv-1", "dev", None)
    cfg = launch.Config(launch=launch.Launch(permission_mode="plan"))  # the person's own flag

    assert mode_of(route(row, tmp_path, cfg)) == "auto"


def test_a_resumed_pane_without_a_role_keeps_the_flag_of_the_person(
    home, conn, roles, row, tmp_path
):
    roles["roles"] = {"dev": {"permission_mode": "auto"}}
    cfg = launch.Config(launch=launch.Launch(permission_mode="plan"))

    assert mode_of(route(row, tmp_path, cfg)) == "plan"


def test_a_resumed_pane_without_a_role_or_a_flag_uses_the_project_default(
    home, conn, roles, row, tmp_path
):
    roles["roles"] = {}
    roles["spawn"] = "acceptEdits"

    assert mode_of(route(row, tmp_path, launch.Config())) == "acceptEdits"


def test_a_new_pane_uses_the_project_default_unless_the_person_set_a_flag(home, roles, tmp_path):
    roles["spawn"] = "auto"
    plain = launch.Config().launch_for("").command("claude")
    flagged = launch.Config(launch=launch.Launch(permission_mode="plan")).launch_for("")

    assert mode_of(start_command.with_mode(plain, cwd=str(tmp_path))) == "auto"
    assert mode_of(start_command.with_mode(flagged.command("claude"), cwd=str(tmp_path))) == "plan"


def test_with_mode_reaches_a_claude_behind_env(home, roles, tmp_path):
    roles["spawn"] = "auto"

    out = start_command.with_mode(["env", "A=1", "claude", "--resume", "x"], cwd=str(tmp_path))

    assert out == ["env", "A=1", "claude", "--permission-mode", "auto", "--resume", "x"]
    assert start_command.with_mode(["vim"], role_mode="auto") == ["vim"]


def test_a_bypass_default_of_a_project_is_not_used(home, roles, tmp_path):
    roles["spawn"] = "bypassPermissions"

    assert mode_of(start_command.with_mode(["claude"], cwd=str(tmp_path))) == ""


def test_a_session_created_with_a_role_runs_with_its_mode(home, roles, monkeypatch, tmp_path):
    roles["roles"] = {"dev": {"permission_mode": "auto"}}
    seen: dict = {}

    def popen(command, **kwargs):
        seen.update(command=command, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)

    sessions_ops.create(str(tmp_path), "do it", role="dev")
    assert mode_of(seen["command"]) == "auto" and seen["env"]["CABILDO_ROLE"] == "dev"

    sessions_ops.create(str(tmp_path), "do it")  # no role: nothing is forced
    assert mode_of(seen["command"]) == "" and seen["env"] is None


def test_sessions_create_refuses_a_role_that_acts_on_others(
    home,
    agent,  # noqa: F811
    monkeypatch,
    tmp_path: Path,
):
    monkeypatch.setattr(config, "authority_refusal", lambda *_a: "role 'lead' may act on others")
    monkeypatch.chdir(tmp_path)

    refused = srv.sessions_create("do it", role="lead")

    assert refused == {"ok": False, "error": "Not started. role 'lead' may act on others"}
