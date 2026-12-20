"""``cabildo connect``: join laptops to each other over SSH, with no PIN and no mDNS.

Run it on one laptop, with the SSH address of each other laptop::

    cabildo connect work-laptop new-laptop

1. It runs ``cabildo machines identity`` on every laptop over SSH: node id, certificate, the
   LAN port the daemon listens on now, and its addresses.
2. It writes one record per other laptop into every laptop's ``~/.cabildo/lan/peers.json``
   (here directly, there with ``cabildo machines accept``). All laptops know each other.
3. It asks every laptop to connect to each record it holds (``cabildo machines probe``), so a
   wrong address or a closed port is named now, not at the first sync.

Whoever can SSH into a laptop as its owner can connect it: that person controls the account
already (decision D-3). A laptop without SSH keeps the PIN: ``cabildo pair``.
"""

from __future__ import annotations

import dataclasses
import ipaddress
import json
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from . import lan, mdns, pair
from .machines import REMOTE_CMD, MachineError, Runner, ssh_run


@dataclass(frozen=True)
class Laptop:
    """One laptop as it describes itself (the output of ``machines identity``)."""

    target: str  # the SSH address used from the laptop that runs connect; "" for that laptop
    node: str
    name: str
    cert: str
    port: int
    addresses: tuple[str, ...]

    @property
    def label(self) -> str:
        return self.name or self.target or self.node[:8]


@dataclass(frozen=True)
class Link:
    """One direction of the mesh: ``source`` connects to ``dest`` at ``address``."""

    source: str
    dest: str
    address: str
    error: str = ""  # "" when the connection with the pinned certificate worked


@dataclass(frozen=True)
class Connected:
    """What ``connect`` did."""

    laptops: tuple[Laptop, ...]
    links: tuple[Link, ...]

    @property
    def problems(self) -> list[Link]:
        return [link for link in self.links if link.error]


# --------------------------------------------------------------------------- #
# On each laptop (run over SSH by connect)
# --------------------------------------------------------------------------- #
def identity() -> dict[str, object]:
    """This laptop's record for the others: node id, certificate, live LAN port, addresses.

    The port is read live (the file the running daemon writes), else it is the fixed
    ``[lan] port``; a daemon that picks any port and is not running has none to give.
    """
    me = pair.load_identity()
    if me is None:
        raise MachineError("this laptop has no `openssl`, so it cannot make a certificate")
    port = lan.live_port() or int(lan.lan_settings().get("port") or 0)
    if port <= 0:
        raise MachineError(
            "the cabildo daemon is not running here, and no fixed port is set, so the LAN "
            "port is not known. Start the daemon (`cabildo doctor` says how), or set "
            "`[lan] port` in ~/.cabildo/config.toml"
        )
    return {
        "node": me.node,
        "name": pair.host_name(),
        "cert": me.cert_pem,
        "port": port,
        "addresses": mdns.local_addresses(),
    }


def accept(records: list[dict[str, object]]) -> dict[str, list[str]]:
    """Save the records another laptop wrote for this one. Returns the nodes saved and skipped.

    A record keeps the SSH address and share list this laptop already has for the node.
    This laptop itself is skipped, and so is a record whose certificate does not parse.
    """
    me = pair.load_identity()
    saved: list[str] = []
    skipped: list[str] = []
    for rec in records:
        node = str(rec.get("node") or "")
        try:
            peer = pair.PairedPeer(
                node=node,
                host=str(rec["host"]),
                port=int(str(rec["port"])),
                cert_pem=str(rec["cert"]),
                paired_at=time.time(),
                name=str(rec.get("name") or ""),
                ssh=str(rec.get("ssh") or ""),
                share=_share(rec.get("share")),
            )
            _ = peer.fingerprint  # raises ValueError for a certificate that does not parse
        except (KeyError, ValueError, TypeError):
            skipped.append(node or "?")
            continue
        if not node or (me is not None and node == me.node):
            skipped.append(node or "?")
            continue
        old = pair.load_peers().get(node)
        if old is not None and old.cert_pem == peer.cert_pem:
            peer = _keep(old, peer)
        pair.save_peer(peer)
        saved.append(node)
    return {"saved": saved, "skipped": skipped}


def _share(raw: object) -> list[str] | None:
    return [str(p) for p in raw] if isinstance(raw, list) else None


def _keep(old: pair.PairedPeer, new: pair.PairedPeer) -> pair.PairedPeer:
    """The new address and name, with what this laptop chose itself kept."""
    return dataclasses.replace(
        new,
        paired_at=old.paired_at,
        ssh=new.ssh or old.ssh,
        share=new.share if new.share is not None else old.share,
    )


def probe() -> dict[str, str]:
    """Connect to every record here with its pinned certificate. Maps node to "" or the error."""
    me = pair.load_identity()
    out: dict[str, str] = {}
    for node, peer in pair.load_peers().items():
        if me is None:
            out[node] = "no certificate here"
            continue
        try:
            with pair.connect(me, peer.host, peer.port, peer):
                pass
            out[node] = ""
        except (OSError, ValueError) as e:
            out[node] = f"{peer.host}:{peer.port}: {e}"
    return out


# --------------------------------------------------------------------------- #
# On the laptop that runs connect
# --------------------------------------------------------------------------- #
PATH_HELP = (
    "`{cmd}` was not found in a non-interactive SSH shell on {target}. That shell does not "
    "read the part of ~/.bashrc below the `case $- in *i*) ;; *) return;; esac` line, so a PATH "
    "set there is missing. Put the PATH line in ~/.profile (bash) or ~/.zshenv (zsh), or pass "
    "--remote-cmd /full/path/to/cabildo"
)


def _remote(run: Runner, target: str, cmd: str, args: list[str], stdin: str | None = None) -> str:
    """The stdout of ``cmd args`` on ``target``; a failure says what to do about it."""
    try:
        done = run(target, [cmd, *args], stdin)
    except subprocess.TimeoutExpired as e:
        raise MachineError(f"{target}: SSH did not answer in {e.timeout:.0f} s") from e
    except OSError as e:
        raise MachineError(f"{target}: cannot run ssh: {e}") from e
    if done.returncode == 0:
        return done.stdout
    err = (done.stderr or done.stdout).strip()
    if done.returncode == 127 or "command not found" in err or "No such file" in err:
        raise MachineError(PATH_HELP.format(cmd=cmd, target=target))
    if done.returncode == 255:
        raise MachineError(
            f"{target}: SSH failed: {err.splitlines()[-1] if err else 'no answer'}. "
            "Check `ssh -o BatchMode=yes " + target + " true` works with no password. "
            "A laptop without SSH connects with `cabildo pair`"
        )
    last = err.splitlines()[-1] if err else f"exit {done.returncode}"
    raise MachineError(f"{target}: `{cmd} {' '.join(args)}` failed: {last}")


def _local_laptop() -> Laptop:
    info = identity()
    return _laptop("", info)


def _laptop(target: str, info: dict[str, object]) -> Laptop:
    addresses = info.get("addresses")
    return Laptop(
        target=target,
        node=str(info["node"]),
        name=str(info.get("name") or ""),
        cert=str(info["cert"]),
        port=int(str(info["port"])),
        addresses=tuple(str(a) for a in addresses) if isinstance(addresses, list) else (),
    )


def _same_net(a: str, b: str) -> bool:
    try:
        return ipaddress.ip_address(a) in ipaddress.ip_network(f"{b}/24", strict=False)
    except ValueError:
        return False


def pick_address(dest: Laptop, source: Laptop, override: str | None = None) -> str:
    """The address of ``dest`` that ``source`` should use: the override, else one on the same
    /24 network as one of ``source``'s addresses, else the first.
    """
    if override:
        return override
    for addr in dest.addresses:
        if any(_same_net(addr, mine) for mine in source.addresses):
            return addr
    return dest.addresses[0] if dest.addresses else "127.0.0.1"


def connect(
    targets: Sequence[str],
    *,
    share: list[str] | None = None,
    remote_cmd: str = REMOTE_CMD,
    addresses: dict[str, str] | None = None,
    run: Runner = ssh_run,
    log: Callable[[str], None] = lambda _m: None,
) -> Connected:
    """Connect this laptop and every laptop in ``targets`` to each other.

    ``share`` is the list of projects each laptop sends to every other (None keeps each
    laptop's ``[lan] share``). ``addresses`` maps a name or SSH address to the IP the others
    should use, when the first guess is wrong. Raises ``MachineError`` before anything is
    written when a laptop cannot be read.
    """
    if not targets:
        raise MachineError("give the SSH address of at least one other laptop")
    over = addresses or {}
    laptops = [_local_laptop()]
    for target in targets:
        log(f"reading {target} over SSH")
        info = json.loads(_remote(run, target, remote_cmd, ["machines", "identity"]))
        laptops.append(_laptop(target, info))
    _refuse_a_copied_identity(laptops)

    records: dict[str, list[dict[str, object]]] = {}
    for src in laptops:
        records[src.node] = [
            {
                "node": dst.node,
                "host": pick_address(dst, src, over.get(dst.target) or over.get(dst.name) or None),
                "port": dst.port,
                "cert": dst.cert,
                "name": dst.name,
                "ssh": dst.target if src.target == "" else "",
                "share": share,
            }
            for dst in laptops
            if dst.node != src.node
        ]
    for src in laptops:
        log(f"writing {len(records[src.node])} record(s) on {src.label}")
        if src.target == "":
            accept(records[src.node])
        else:
            payload = json.dumps(records[src.node])
            _remote(run, src.target, remote_cmd, ["machines", "accept"], payload)

    links: list[Link] = []
    for src in laptops:
        log(f"checking the connections of {src.label}")
        if src.target == "":
            result = probe()
        else:
            result = json.loads(_remote(run, src.target, remote_cmd, ["machines", "probe"]))
        for rec in records[src.node]:
            node = str(rec["node"])
            dst = next(lp for lp in laptops if lp.node == node)
            links.append(Link(src.label, dst.label, str(rec["host"]), result.get(node, "")))
    return Connected(tuple(laptops), tuple(links))


def _refuse_a_copied_identity(laptops: list[Laptop]) -> None:
    """Two laptops with one node id (one imported the other's keys) cannot be paired."""
    seen: dict[str, Laptop] = {}
    for lp in laptops:
        other = seen.get(lp.node)
        if other is not None:
            raise MachineError(
                f"{lp.label} and {other.label} have the same node id: one copied the other's "
                "~/.cabildo/lan folder (an import with keys). On one of them, delete "
                "~/.cabildo/lan and ~/.cabildo/lan.json and restart the daemon, then connect again"
            )
        seen[lp.node] = lp


def report(done: Connected) -> str:
    """The text ``cabildo connect`` prints."""
    names = ", ".join(lp.label for lp in done.laptops)
    lines = [f"connected {len(done.laptops)} laptops to each other: {names}"]
    ok = len(done.links) - len(done.problems)
    lines.append(f"{ok} of {len(done.links)} connections work")
    for link in done.problems:
        lines.append(
            f"  {link.source} cannot reach {link.dest} at {link.address}: {link.error}. "
            f"Check the daemon runs there and the port is open; or give another address with "
            f"--address {link.dest}=IP"
        )
    return "\n".join(lines)
