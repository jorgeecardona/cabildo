"""``browser.log``: what went wrong between agents, the browser server and the extension.

One JSON object per line in ``~/.cabildo/browser.log`` (private to you). It grows to 1 MB, then
the file moves to ``browser.log.1``. Writing never raises: a log must not break a tool call.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from cabildo import store

LIMIT_BYTES = 1_000_000
_TEXT = 400  # characters of one text field, enough for an error and no page content to speak of


def path() -> Path:
    """The log file."""
    return store.home() / "browser.log"


def record(event: str, **fields: Any) -> None:
    """Append one line: the time, the process, ``event`` and ``fields``."""
    cut = {k: v[:_TEXT] if isinstance(v, str) else v for k, v in fields.items()}
    line = json.dumps(
        {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "pid": os.getpid(), "event": event, **cut},
        default=str,
    )
    try:
        file = path()
        file.parent.mkdir(parents=True, exist_ok=True)
        if file.exists() and file.stat().st_size > LIMIT_BYTES:
            file.replace(file.with_name(file.name + ".1"))
        fd = os.open(file, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as out:
            out.write(line + "\n")
    except OSError:
        return
