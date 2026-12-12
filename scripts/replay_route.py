#!/usr/bin/env python3
"""Replay the prompts you typed through ``route`` and print hit, ask and wrong-send rates.

Usage: python scripts/replay_route.py [--days 30] [--limit 500]

It copies the bus database first, so nothing in ``~/.cabildo`` changes.
"""

from __future__ import annotations

import argparse
import sqlite3
import tempfile
import time
from pathlib import Path

from cabildo import route_replay, store


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--days", type=float, default=30.0)
    ap.add_argument("--limit", type=int, default=500, help="the most recent prompts to replay")
    args = ap.parse_args()
    src = store.db_path()
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "chat.db"
        with sqlite3.connect(f"file:{src}?mode=ro", uri=True) as a, sqlite3.connect(copy) as b:
            a.backup(b)
        conn = sqlite3.connect(copy)
        conn.row_factory = sqlite3.Row
        unnamed, named = route_replay.replay(conn, time.time() - args.days * 86400, args.limit)
    for label, group in (("no project named", unnamed), ("project named", named)):
        r = route_replay.rates(group)
        print(
            f"{label}: {r.total} prompts · hit {r.hit:.0%} · ask {r.ask:.0%} "
            f"(right project listed in {r.listed:.0%} of asks) · wrong send {r.wrong:.0%}"
        )
    wrong = route_replay.rates(unnamed).wrong
    ok = wrong <= route_replay.WRONG_SEND_LIMIT
    print(
        f"auto-send allowed: {'yes' if ok else 'no'} (wrong send limit {route_replay.WRONG_SEND_LIMIT:.0%})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
