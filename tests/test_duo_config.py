"""Wiring the GitLab Duo CLI onto the bus: the cabildo MCP entry, tagged duo, merged into
Duo's ``mcp.json``.
"""

from __future__ import annotations

import json

import pytest

from cabildo import duo_config as dc


@pytest.fixture
def duo_home(tmp_path, monkeypatch):
    monkeypatch.delenv("GLAB_CONFIG_DIR", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path / ".gitlab" / "duo"


def test_config_path_default_is_home_gitlab_duo(duo_home):
    assert dc.config_path() == duo_home / "mcp.json"


def test_config_path_follows_xdg_then_glab_config_dir(duo_home, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert dc.config_path() == tmp_path / "xdg" / "gitlab" / "duo" / "mcp.json"
    monkeypatch.setenv("GLAB_CONFIG_DIR", str(tmp_path / "glab"))
    assert dc.config_path() == tmp_path / "glab" / "duo" / "mcp.json"


def test_apply_writes_the_cabildo_entry_tagged_duo(duo_home):
    p, what = dc.apply(project="cabildo", home="/opt/cabildo-home")
    assert what == "added"
    entry = json.loads(p.read_text())["mcpServers"]["cabildo"]
    assert entry["type"] == "stdio"
    assert entry["approvedTools"] is True
    assert entry["env"] == {
        "CABILDO_CLIENT": "duo",
        "CABILDO_HOME": "/opt/cabildo-home",
        "CABILDO_PROJECT": "cabildo",
    }
    assert isinstance(entry["command"], str)
    assert isinstance(entry["args"], list)


def test_apply_is_idempotent_and_leaves_other_servers_alone(duo_home):
    dc.config_path().parent.mkdir(parents=True)
    dc.config_path().write_text(json.dumps({"mcpServers": {"theirs": {"command": "x"}}}))
    assert dc.apply()[1] == "added"
    assert dc.apply()[1] == "unchanged"
    data = json.loads(dc.config_path().read_text())
    assert set(data["mcpServers"]) == {"theirs", "cabildo"}


def test_apply_updates_a_changed_entry(duo_home):
    dc.apply(project="one")
    assert dc.apply(project="two")[1] == "updated"


def test_remove_takes_out_cabildo_only(duo_home):
    dc.config_path().parent.mkdir(parents=True)
    dc.config_path().write_text(json.dumps({"mcpServers": {"theirs": {"command": "x"}}}))
    dc.apply()
    p, what = dc.remove()
    assert what == "removed"
    assert set(json.loads(p.read_text())["mcpServers"]) == {"theirs"}
    assert dc.remove()[1] == "absent"


def test_remove_without_a_file_is_absent(duo_home):
    assert dc.remove()[1] == "absent"


def test_malformed_config_raises_rather_than_clobbering(duo_home):
    dc.config_path().parent.mkdir(parents=True)
    dc.config_path().write_text("[]")
    with pytest.raises(ValueError, match="not a JSON object"):
        dc.apply()
    assert dc.config_path().read_text() == "[]"


def test_preview_changes_nothing_on_disk(duo_home):
    text = dc.preview(project="cabildo")
    assert json.loads(text)["mcpServers"]["cabildo"]["env"]["CABILDO_CLIENT"] == "duo"
    assert not dc.config_path().exists()
