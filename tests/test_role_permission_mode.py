"""ROLES-16: a role sets the permission mode of its sessions, and the caller cannot widen it."""

from __future__ import annotations

import pytest

from cabildo import config, host_client, siblings, start_command, store
from cabildo import mcp_server as srv
from tests.conftest import make_session

from .host_helpers import read_until
from .test_siblings import agent, attach, fake_claude  # noqa: F401


@pytest.fixture
def roles(monkeypatch):
    holder: dict = {}
    monkeypatch.setattr(config, "get", lambda *a, **k: holder.get("roles", {}))
    return holder


def test_the_role_key_is_read(roles):
    roles["roles"] = {"dev": {"permission_mode": "auto"}, "qa": {"text": "."}}
    specs = config.role_specs()
    assert specs["dev"].permission_mode == "auto" and specs["qa"].permission_mode == ""
    assert config.role_permission_mode("dev", None, None) == "auto"
    assert config.role_permission_mode("nobody", None, None) == ""


@pytest.mark.parametrize("bad", ["bypassPermissions", "bypass", 3, "a b", ""])
def test_a_role_cannot_skip_permissions(roles, bad):
    roles["roles"] = {"dev": {"permission_mode": bad}}
    assert config.role_specs()["dev"].permission_mode == ""


def test_the_role_mode_replaces_the_one_in_the_command(home):
    out = start_command.command(
        ["claude", "--permission-mode", "plan", "--model", "x", "--permission-mode=acceptEdits"],
        role_mode="auto",
    )
    assert out.count("--permission-mode") == 1 and not any("=acceptEdits" in w for w in out)
    assert out[out.index("--permission-mode") + 1] == "auto"
    assert out[-2:] == ["--model", "x"]


def test_the_host_applies_the_mode_of_the_role_in_the_environment(home, roles, monkeypatch):
    roles["roles"] = {"dev": {"permission_mode": "auto"}}
    sent: dict = {}

    def request(op, **params):
        sent.update(params)
        raise host_client.ClientError("stop here")

    monkeypatch.setattr(host_client, "request", request)
    for role, want in (("dev", "auto"), ("other", "plan")):
        with pytest.raises(host_client.ClientError):
            host_client.start_session(
                ["claude", "--permission-mode", "plan"],
                cwd=str(home),
                env={"CABILDO_ROLE": role},
            )
        command = sent["command"]
        assert command[command.index("--permission-mode") + 1] == want


def test_a_sibling_of_a_role_ignores_the_callers_mode(
    session_host,
    fake_claude,  # noqa: F811
    roles,
    tmp_path,
):
    roles["roles"] = {"dev": {"permission_mode": "auto"}}
    record = siblings.start(
        parent_id="P1", cwd=str(tmp_path), permission_mode="acceptEdits", role="dev"
    )
    seen, _ = read_until(attach(session_host, fake_claude, record.id), b"ROLE [dev]")
    assert b" --permission-mode auto " in seen and b"acceptEdits" not in seen


def test_a_sibling_of_a_role_without_a_mode_keeps_the_callers(
    session_host,
    fake_claude,  # noqa: F811
    roles,
    tmp_path,
):
    roles["roles"] = {"dev": {"text": "."}}
    record = siblings.start(parent_id="P1", cwd=str(tmp_path), permission_mode="plan", role="dev")
    seen, _ = read_until(attach(session_host, fake_claude, record.id), b"ROLE [dev]")
    assert b"--permission-mode plan" in seen


def test_bypass_stays_refused_for_an_agent(agent, tmp_path):  # noqa: F811
    refused = srv.sibling_start(cwd=str(tmp_path), permission_mode="bypassPermissions")
    assert refused["ok"] is False and "bypassPermissions" in refused["error"]


def _sent(monkeypatch) -> dict:
    sent: dict = {}

    def request(op, **params):
        sent.update(params)
        raise host_client.ClientError("stop here")

    monkeypatch.setattr(host_client, "request", request)
    return sent


def _mode(command: list[str]) -> str:
    return command[command.index("--permission-mode") + 1] if "--permission-mode" in command else ""


def test_a_resume_uses_the_mode_of_the_role_the_conversation_holds(home, roles, conn, monkeypatch):
    roles["roles"] = {"dev": {"permission_mode": "auto"}}
    make_session(conn, "conv-1")
    store.set_role(conn, "conv-1", "dev", None)
    sent = _sent(monkeypatch)
    for command, conversation in (
        (["claude", "--resume", "conv-1", "--permission-mode", "plan"], ""),  # wake, in_use
        (["claude", "--permission-mode", "plan"], "conv-1"),  # workspace
    ):
        with pytest.raises(host_client.ClientError):
            host_client.start_session(command, cwd=str(home), session_id=conversation)
        assert _mode(sent["command"]) == "auto"
    with pytest.raises(host_client.ClientError):  # a conversation with no role keeps the flag
        host_client.start_session(
            ["claude", "--resume", "other", "--permission-mode", "plan"], cwd=str(home)
        )
    assert _mode(sent["command"]) == "plan"


def test_a_spawned_agent_uses_the_mode_of_its_role_else_accept_edits(roles, monkeypatch):
    monkeypatch.setattr(config, "spawn_permission_mode", lambda *_a: "")
    roles["roles"] = {"dev": {"permission_mode": "auto"}}
    argv = ["claude", "-p", "task"]
    mode = config.role_permission_mode("dev", "/r", "p")
    assert _mode(start_command.command(argv, default_mode="acceptEdits", role_mode=mode)) == "auto"
    assert _mode(start_command.command(argv, default_mode="acceptEdits")) == "acceptEdits"
