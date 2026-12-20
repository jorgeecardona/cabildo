"""The laptops this one syncs with: list them, see what each receives, remove one.

``cabildo machines`` reads ``~/.cabildo/lan/peers.json`` (who is paired), ``status.json`` (the
last pull from each) and the bus (which rooms and projects each laptop receives). It needs no
daemon. ``cabildo machines revoke NAME`` deletes the record here, and on the other laptop over
SSH when this laptop knows how to reach it.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

from . import cloud, lan, pair, store

SSH_TIMEOUT = 30.0
REMOTE_CMD = "cabildo"


class MachineError(Exception):
    """A request about a laptop that cannot be done; the message says what to do."""


@dataclass(frozen=True)
class Machine:
    """One paired laptop, as ``cabildo machines`` shows it."""

    node: str
    name: str
    host: str
    port: int
    paired_at: float
    pending: bool
    ssh: str
    last_sync: float | None  # None: no pull has finished yet
    error: str  # "" when the last pull worked
    refused: tuple[str, ...]  # rooms whose posts were skipped, with the reason
    rooms: tuple[str, ...]  # rooms this laptop sends to that one
    projects: tuple[str, ...]  # projects this laptop sends to that one

    @property
    def label(self) -> str:
        return self.name or self.host


def list_machines() -> list[Machine]:
    """Every paired laptop with its last sync and what it receives from this one."""
    peers = pair.load_peers()
    status = lan.load_status()
    default = lan.lan_settings().get("share") or []
    exclude = {cloud.project_key(p) for p in lan.lan_settings().get("exclude") or []}
    from . import config

    general = (config.chat_room() or store.DEFAULT_TOPIC) if config.share_general() else None
    out: list[Machine] = []
    conn = store.connect()
    try:
        for node, peer in peers.items():
            st = status.get(node)
            rooms, projects = lan.receives(
                conn, node, lan.peer_share(peer, default), exclude, general
            )
            out.append(
                Machine(
                    node=node,
                    name=peer.name,
                    host=peer.host,
                    port=peer.port,
                    paired_at=peer.paired_at,
                    pending=peer.pending,
                    ssh=peer.ssh,
                    last_sync=st.at if st and st.at else None,
                    error=st.error if st else "",
                    refused=tuple(st.refused) if st else (),
                    rooms=tuple(rooms),
                    projects=tuple(projects),
                )
            )
    finally:
        conn.close()
    return sorted(out, key=lambda m: (m.label, m.node))


def _ago(ts: float, now: float) -> str:
    secs = max(0, int(now - ts))
    if secs < 120:
        return f"{secs} s ago"
    if secs < 7200:
        return f"{secs // 60} min ago"
    return f"{secs // 3600} h ago"


def describe(m: Machine, now: float | None = None) -> str:
    """The lines ``cabildo machines`` prints for one laptop."""
    t = now or time.time()
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(m.paired_at)) if m.paired_at else "?"
    if m.pending:
        sync = "waiting for its first pull"
    elif m.last_sync is None:
        sync = "no sync yet"
    else:
        sync = f"last sync {_ago(m.last_sync, t)}" + (f", FAILED: {m.error}" if m.error else ", ok")
    lines = [f"{m.label}  {m.host}:{m.port}  paired {stamp}  {sync}"]
    lines.append(f"  node {m.node[:8]}" + (f"  ssh {m.ssh}" if m.ssh else "  no ssh address"))
    lines.append("  receives rooms: " + (", ".join(f"#{r}" for r in m.rooms) or "none"))
    lines.append("  receives projects: " + (", ".join(m.projects) or "none"))
    lines += [f"  not merged: {r}" for r in m.refused]
    return "\n".join(lines)


def find(token: str) -> pair.PairedPeer:
    """The one paired laptop that ``token`` names: its host name, address, or a node id prefix."""
    peers = list(pair.load_peers().values())
    want = token.strip().lower()
    hits = [
        p
        for p in peers
        if want in (p.name.lower(), p.host.lower(), p.ssh.lower()) or p.node.startswith(want)
    ]
    if not hits:
        known = ", ".join(p.label for p in peers) or "none paired"
        raise MachineError(f"no paired laptop is called {token!r} (paired: {known})")
    if len(hits) > 1:
        raise MachineError(
            f"{token!r} names {len(hits)} laptops: "
            + ", ".join(f"{p.label} ({p.node[:8]})" for p in hits)
        )
    return hits[0]


Runner = Callable[[str, list[str], str | None], "subprocess.CompletedProcess[str]"]


def ssh_run(
    target: str, remote: list[str], stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Run ``remote`` on ``target`` over SSH, never asking a question (``BatchMode``)."""
    argv = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        target,
        shlex.join(remote),
    ]
    return subprocess.run(
        argv, input=stdin, capture_output=True, text=True, timeout=SSH_TIMEOUT, check=False
    )


@dataclass(frozen=True)
class Revoked:
    """What ``revoke`` did on each side."""

    label: str
    here: bool  # the record on this laptop was deleted
    there: str  # "removed" | "none" | "no ssh" | "failed"
    detail: str = ""

    def lines(self) -> list[str]:
        out = [
            f"removed {self.label} on this laptop" if self.here else f"{self.label}: no record here"
        ]
        if self.there == "removed":
            out.append(f"removed this laptop on {self.label} over SSH")
        elif self.there == "none":
            out.append(f"{self.label} had no record of this laptop")
        elif self.there == "no ssh":
            out.append(
                f"no SSH address for {self.label}: its next pull is refused and it removes this "
                "laptop then. To do it now: `cabildo machines forget <this laptop's node>` on it, "
                "or revoke again with --ssh HOST"
            )
        else:
            out.append(
                f"could not reach {self.label} over SSH ({self.detail}). Its next pull is "
                "refused and it removes this laptop then"
            )
        return out


def revoke(
    token: str,
    *,
    ssh: str = "",
    remote_cmd: str = REMOTE_CMD,
    run: Runner = ssh_run,
) -> Revoked:
    """Delete the record of one laptop here, then there over SSH.

    The record here goes first, so a pull that is running when you revoke is the last one
    served. ``ssh`` overrides the SSH address stored with the record.
    """
    peer = find(token)
    me = pair.load_identity()
    removed = pair.remove_peer(peer.node)
    target = ssh or peer.ssh
    if me is None or not target:
        return Revoked(peer.label, removed is not None, "no ssh")
    try:
        done = run(target, [remote_cmd, "machines", "forget", me.node], None)
    except (OSError, subprocess.TimeoutExpired) as e:
        return Revoked(peer.label, removed is not None, "failed", str(e))
    if done.returncode != 0:
        why = (done.stderr or done.stdout).strip().splitlines()
        return Revoked(
            peer.label, removed is not None, "failed", why[-1] if why else f"exit {done.returncode}"
        )
    try:
        gone = bool(json.loads(done.stdout).get("removed"))
    except ValueError:
        gone = False
    return Revoked(peer.label, removed is not None, "removed" if gone else "none")


def forget(node: str) -> bool:
    """Delete the record of ``node`` on this laptop (run over SSH by ``revoke``)."""
    return pair.remove_peer(node) is not None


def as_dicts(machines: list[Machine]) -> list[dict[str, Any]]:
    """The machines as plain data, for ``--json`` and the ``peers`` tool."""
    return [asdict(m) | {"label": m.label} for m in machines]
