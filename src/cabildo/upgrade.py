"""upgrade.py: tell a running MCP server that newer cabildo code is installed.

The server compares the version it loaded with the ``__version__`` literal in the installed
``__init__.py``. When they differ and a fresh interpreter can import the new code, the server
starts itself again (see ``mcp_stdio.McpServer._restart``).
"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from pathlib import Path

from . import __file__ as _init_file
from . import __version__
from .mcp_stdio import RESTARTED_VAR

SETTLE_SECONDS = 2.0  # an install writes many files: wait until it stops touching __init__
PREFLIGHT_SECONDS = 30.0
_VERSION = re.compile(r'^__version__\s*=\s*"([^"]+)"', re.MULTILINE)

_loaded = __version__
_refused = ""  # a version whose preflight failed: not tried again until it changes
_passed = ""  # a version whose preflight passed


def installed_version() -> str | None:
    """The ``__version__`` written in the installed package, or None when it cannot be read."""
    try:
        text = Path(_init_file).read_text(encoding="utf-8")
    except OSError:
        return None
    found = _VERSION.search(text)
    return found.group(1) if found else None


def _settled() -> bool:
    try:
        return time.time() - Path(_init_file).stat().st_mtime >= SETTLE_SECONDS
    except OSError:
        return False


def _imports(module: str) -> bool:
    """True when a new interpreter can import ``module`` from the installed code."""
    try:
        done = subprocess.run(
            [sys.executable, "-c", f"import {module}"],
            capture_output=True,
            timeout=PREFLIGHT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def newer_code_installed(module: str = "cabildo.mcp_server") -> bool:
    """True when the installed version differs from the loaded one and the new code imports.

    The answer is asked for every message, so each version is checked by a new interpreter once,
    pass or fail.
    """
    global _refused, _passed
    now = installed_version()
    if now is None or now in (_loaded, _refused) or not _settled():
        return False
    if now == _passed:
        return True
    if _imports(module):
        _passed = now
        return True
    _refused = now
    return False


def restarted_at(environ: bytes) -> float:
    """When a server last restarted itself, from the bytes of its ``/proc/<pid>/environ``."""
    prefix = RESTARTED_VAR.encode() + b"="
    for entry in environ.split(b"\0"):
        if entry.startswith(prefix):
            try:
                return float(entry[len(prefix) :])
            except ValueError:
                return 0.0
    return 0.0
