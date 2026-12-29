"""A wrong musil version stops only the features that use it (REL-13)."""

from __future__ import annotations

import os
import subprocess
import sys

#: Stands for musil 0.36.12: the package imports, ``musil.machine`` does not.
_OLD_MUSIL = "Action = Model = object\n"

_SCRIPT = """
import cabildo.daemon
from cabildo import mcp_server, store

with store.connect() as conn:
    store.register_session(conn, "me", cwd="/x", project="/x", project_name="x", claude_pid=1)
mcp_server._me = lambda conn: "me"
assert mcp_server.send("hi", topic="general")
assert "messages" in mcp_server.inbox()
assert mcp_server.list_agents() is not None
assert mcp_server.intents() is not None
try:
    mcp_server.claim("r")
except ImportError as exc:
    print("claim needs musil:", exc)
"""


def test_an_old_musil_stops_only_the_features_that_use_it(home, tmp_path):
    (tmp_path / "musil").mkdir()
    (tmp_path / "musil" / "__init__.py").write_text(_OLD_MUSIL)
    env = {**os.environ, "PYTHONPATH": str(tmp_path)}
    done = subprocess.run(
        [sys.executable, "-c", _SCRIPT], env=env, capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr
    assert "claim needs musil: No module named 'musil.machine'" in done.stdout
