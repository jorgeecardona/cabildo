"""Wire the GitLab Duo CLI (``duo``) onto the same cabildo bus Claude Code and Codex use.

Duo reads MCP servers from ``mcp.json`` under a ``"mcpServers"`` object, each a
``{"type": "stdio", "command": ..., "args": [...], "env": {...}, "approvedTools": ...}``
entry. The file is the first of these that applies:

1. ``$GLAB_CONFIG_DIR/duo/mcp.json``
2. ``$XDG_CONFIG_HOME/gitlab/duo/mcp.json``
3. ``~/.gitlab/duo/mcp.json``

Duo has no ``mcp add`` command, so cabildo edits the JSON the same careful way
``opencode_config`` does: only the ``cabildo`` entry is written or removed, and every other
server and unrelated key stays as it was.

Two settings matter:

- ``CABILDO_CLIENT=duo`` tags the session as Duo on the bus. Without it the session shows up as
  ``claude``.
- ``approvedTools`` is ``true``. Duo asks before every MCP tool call otherwise, and a bus tool
  that waits for a person on every ``send`` or ``read`` is not usable.

Duo has no cabildo hook adapter. Its hooks (``hooks.json``) support only ``SessionStart``,
so nothing runs before a tool call and file leases cannot be enforced. A Duo session gets
messaging, presence and advisory claims.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from .mcp_config import mcp_command

SERVER_NAME = "cabildo"
CLIENT = "duo"


def server_env(project: str | None = None, home: str | None = None) -> dict[str, str]:
    """Environment cabildo needs on the Duo-spawned MCP server, in a stable order."""
    env: dict[str, str] = {"CABILDO_CLIENT": CLIENT}
    if home:
        env["CABILDO_HOME"] = home
    if project:
        env["CABILDO_PROJECT"] = project
    return env


def mcp_entry(project: str | None = None, home: str | None = None) -> dict:
    """The ``mcpServers.cabildo`` value: the ``cabildo-mcp`` launch, tagged ``duo``."""
    command, *args = mcp_command()
    return {
        "type": "stdio",
        "command": command,
        "args": args,
        "env": server_env(project, home),
        "approvedTools": True,
    }


def config_path() -> Path:
    """Where Duo looks for ``mcp.json`` on this machine."""
    glab = os.environ.get("GLAB_CONFIG_DIR", "").strip()
    if glab:
        return Path(glab) / "duo" / "mcp.json"
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg) / "gitlab" / "duo" / "mcp.json"
    return Path.home() / ".gitlab" / "duo" / "mcp.json"


def load(path: Path) -> dict:
    """Duo's MCP config, or ``{}`` when the file is missing or empty.

    Raises:
        ValueError: The file is not a JSON object. A malformed file is never overwritten.
    """
    if not path.exists():
        return {}
    text = path.read_text().strip()
    if not text:
        return {}
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    return data


def _servers(data: dict) -> dict:
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError("mcp.json: 'mcpServers' is not an object")
    return servers


def apply(project: str | None = None, home: str | None = None) -> tuple[Path, str]:
    """Register the cabildo MCP server in Duo's config.

    Returns:
        The config path and ``"added"``, ``"updated"`` or ``"unchanged"``.
    """
    p = config_path()
    data = load(p)
    servers = _servers(data)
    want = mcp_entry(project, home)
    had = SERVER_NAME in servers
    unchanged = servers.get(SERVER_NAME) == want
    if not unchanged:
        servers[SERVER_NAME] = want
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, indent=2) + "\n")
    return p, ("unchanged" if unchanged else ("updated" if had else "added"))


def remove() -> tuple[Path, str]:
    """Drop the cabildo entry from Duo's config and leave everything else.

    Returns:
        The config path and ``"removed"`` or ``"absent"``.
    """
    p = config_path()
    if not p.exists():
        return p, "absent"
    data = load(p)
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or SERVER_NAME not in servers:
        return p, "absent"
    del servers[SERVER_NAME]
    p.write_text(json.dumps(data, indent=2) + "\n")
    return p, "removed"


def preview(project: str | None = None, home: str | None = None) -> str:
    """What ``apply`` would write into ``mcp.json``, for ``--print``."""
    data = load(config_path())
    _servers(data)[SERVER_NAME] = mcp_entry(project, home)
    return json.dumps(data, indent=2) + "\n"
