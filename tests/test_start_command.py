"""Every session cabildo starts gets the same permission flags."""

from __future__ import annotations

from cabildo import host_client, start_command
from cabildo.mcp_server import mcp


def test_claude_gets_cabildos_tools_before_its_prompt(home):
    out = start_command.command(["/usr/bin/claude", "--model", "opus", "do it"])
    assert out[0] == "/usr/bin/claude"
    assert out[1].startswith("--allowedTools=")
    assert "mcp__cabildo__set_role" in out[1]
    assert out[-1] == "do it"
    assert "--permission-mode" not in out


def test_the_permission_mode_is_one_setting(home):
    (home / "config.toml").write_text('[spawn]\npermission_mode = "auto"\n')
    out = start_command.command(["claude"], default_mode="acceptEdits")
    assert out[out.index("--permission-mode") + 1] == "auto"
    asked = start_command.command(["claude", "--permission-mode", "plan"])
    assert asked.count("--permission-mode") == 1 and "plan" in asked


def test_other_commands_are_left_alone(home):
    for argv in (["sh", "-c", "x"], ["claude", "attach", "abc"], ["vim", "claude"]):
        assert start_command.command(argv) == argv
    assert start_command.command(["env", "A=1", "claude"])[3].startswith("--allowedTools=")


def test_a_hosted_session_starts_through_it(home, monkeypatch):
    sent = {}

    def request(op, **params):
        sent.update(params)
        raise host_client.ClientError("stop here")

    monkeypatch.setattr(host_client, "request", request)
    try:
        host_client.start_session(["claude"], cwd=".")
    except host_client.ClientError:
        pass
    assert sent["command"][1].startswith("--allowedTools=")


def test_every_cabildo_tool_is_allowed_or_prompted(home):
    names = set(mcp._tools)
    listed = [*start_command.ALLOWED, *start_command.PROMPTED]
    assert len(listed) == len(set(listed))
    assert set(listed) == names
