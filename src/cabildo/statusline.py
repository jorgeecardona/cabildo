"""The Claude Code status line command that stores the subscription's usage limits.

Claude Code runs the command from ``statusLine`` in ``settings.json`` after each reply and
writes a JSON document to its stdin. That document carries ``rate_limits``: the percent used
and the reset time of the 5-hour and the 7-day limit. This command stores them where the
workspace reads them (``plan.ingest``). It reads no login and calls no API.

    cabildo-statusline                       # store the limits, print an empty status line
    cabildo-statusline --then "my-status.sh" # also run your own status line command on the
                                             # same stdin and print its output

Any failure ends with exit code 0 and no output: a status line must never break a session.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import subprocess
import sys
import time

from cabildo.workspace import plan

USAGE = "usage: cabildo-statusline [--then COMMAND]"


def main(argv: list[str] | None = None) -> int:
    """Store the limits from stdin; with ``--then``, run that command on the same stdin."""
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] in ("-h", "--help"):
        print(USAGE)
        return 0
    then = args[1] if len(args) == 2 and args[0] == "--then" else None
    if args and then is None:
        print(USAGE, file=sys.stderr)
        return 2
    data = sys.stdin.buffer.read()
    with contextlib.suppress(ValueError, OSError, sqlite3.Error):
        plan.ingest(json.loads(data), time.time())
    if then is None:
        return 0
    return subprocess.run(then, shell=True, input=data, check=False).returncode  # noqa: S602
