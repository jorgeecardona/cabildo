"""LAN pairing and TLS: two machines pair once with a 6-digit PIN, then sync over
mutual TLS with each other's pinned certificate.

Flow:

1. Machine A: ``request("pair")``. The daemon mints a PIN, opens a 120 s pairing
   window, and marks its mDNS announcement (``mdns.py``) as pairing.
2. Machine B: ``request("pair", {"pin": "482913"})``. The daemon finds the one
   machine announcing a pairing over mDNS (or uses ``host`` + ``port`` if given), connects
   over TLS, and both sides prove the PIN with an HMAC over both certificate
   fingerprints and both nonces.
3. Each side stores the other's certificate. Every later sync is mutual TLS
   against the stored certificates. The PIN is never used again.

The PIN is not a secret against the network: it keeps agents of different projects
from pairing by accident, on a network assumed to be safe. The window lasts 10
minutes and closes on a right PIN or after 5 wrong ones. The announcement carries
no hash of the PIN, since a 6-digit PIN behind a hash is guessed in milliseconds.

Certificates are made once with the ``openssl`` CLI (stdlib ``ssl`` cannot make
them). Without ``openssl`` the LAN service stays off.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import hashlib
import hmac
import json
import secrets
import shutil
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from musil import Action, Model
from musil.machine import Conflict, Machine, Refused

from . import store

PROTO = 2
# The PIN only keeps projects apart on a network that is assumed safe, so the window is
# long enough to relay it between two Claude sessions, and a typo is not fatal.
PAIR_WINDOW = 600.0
# A record that A saved for a joiner stays pending until the joiner's first pull confirms it.
# A joiner that never pulls (its "ok" was lost) leaves nothing behind after this many seconds.
PENDING_TTL = 120.0
NOT_PAIRED = "not_paired"  # the ``code`` of an answer that refuses a laptop A has no record of
MAX_TRIES = 5
_TIMEOUT = 10.0
_RECV_CAP = 16 * 1024 * 1024


# --------------------------------------------------------------------------- #
# Data
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Identity:
    """This machine's node id and TLS certificate."""

    node: str
    cert_path: Path
    key_path: Path
    cert_pem: str

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.cert_pem)


@dataclass(frozen=True)
class PairedPeer:
    """A machine this one paired with, and where to reach it."""

    node: str
    host: str
    port: int
    cert_pem: str
    paired_at: float
    name: str = ""  # the laptop's host name, for messages; empty when it did not say
    pending_since: float = 0.0  # >0: saved by a pairing, not yet confirmed by its first pull
    ssh: str = ""  # how this laptop reaches that one over SSH ("" when it paired by PIN)
    # Projects this laptop sends to that one besides those it has an agent in. None: use the
    # ``[lan] share`` of the machine-wide config.
    share: list[str] | None = None

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.cert_pem)

    @property
    def pending(self) -> bool:
        return self.pending_since > 0

    @property
    def label(self) -> str:
        """How a message names this laptop: its host name, else its address."""
        return self.name or self.host


@dataclass(frozen=True)
class Window:
    """An open pairing window on this machine. One attempt, then it closes."""

    pin: str
    nonce: str
    expires_at: float


@dataclass(frozen=True)
class Closed:
    """A pairing window that ended, and why. Kept so a late joiner is told the reason."""

    pin: str
    reason: str  # "used" | "tries" | "expired" | "replaced"
    at: float
    node: str = ""  # who used it ("used" only)
    name: str = ""

    @property
    def message(self) -> str:
        """What to tell the laptop that tried this PIN."""
        when = _clock(self.at)
        if self.reason == "used":
            who = self.name or self.node[:8] or "another laptop"
            return (
                f"this PIN was already used by {who} at {when}. A PIN works for one laptop. "
                "Ask for a new PIN: run `cabildo pair` on this laptop"
            )
        if self.reason == "tries":
            return (
                f"too many wrong PINs, the pairing window closed at {when}. "
                "Ask for a new PIN: run `cabildo pair` on this laptop"
            )
        if self.reason == "expired":
            return (
                f"the pairing window closed at {when} (it stays open {int(PAIR_WINDOW // 60)} "
                "minutes). Ask for a new PIN: run `cabildo pair` on this laptop"
            )
        return (
            f"this PIN was replaced by a newer one at {when}. Use the PIN shown last on this laptop"
        )


def _clock(ts: float) -> str:
    """``YYYY-MM-DD HH:MM:SS`` in local time."""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def host_name() -> str:
    """This laptop's host name, sent to a peer so its messages can name this laptop."""
    return socket.gethostname()


def lan_dir() -> Path:
    return store.home() / "lan"


def fingerprint(cert_pem: str) -> str:
    """The sha256 of the certificate's DER bytes, hex."""
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert_pem)).hexdigest()


def openssl_available() -> bool:
    return shutil.which("openssl") is not None


def load_identity() -> Identity | None:
    """This machine's identity, made on first call. None without ``openssl``."""
    d = lan_dir()
    cert, key, node_file = d / "node.crt", d / "node.key", d / "node.json"
    if not (cert.exists() and key.exists() and node_file.exists()):
        if not openssl_available():
            return None
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        node = secrets.token_hex(16)
        rc = subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:prime256v1",
                "-nodes",
                "-days",
                "3650",
                "-subj",
                f"/CN=cabildo-{node}",
                "-keyout",
                str(key),
                "-out",
                str(cert),
            ],
            capture_output=True,
            check=False,
        ).returncode
        if rc != 0:
            return None
        key.chmod(0o600)
        node_file.write_text(json.dumps({"node": node}))
    node = str(json.loads(node_file.read_text())["node"])
    return Identity(node=node, cert_path=cert, key_path=key, cert_pem=cert.read_text())


def _peers_file() -> Path:
    return lan_dir() / "peers.json"


_PEER_FIELDS = {f.name for f in dataclasses.fields(PairedPeer)}


def load_peers() -> dict[str, PairedPeer]:
    try:
        raw = json.loads(_peers_file().read_text())
    except (OSError, ValueError):
        return {}
    return {p["node"]: PairedPeer(**{k: v for k, v in p.items() if k in _PEER_FIELDS}) for p in raw}


@contextlib.contextmanager
def _peers_locked() -> Iterator[None]:
    """Hold an exclusive lock on the peers file, across processes.

    The daemon's connection threads, ``cabildo connect`` over SSH and ``cabildo revoke`` all
    read, change and write ``peers.json``. Without the lock the last writer drops the others.
    """
    lan_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
    with (lan_dir() / "peers.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


NONE = "none"
"""The status of a node with no record."""


def _peer_action(name: str, sources: tuple[str, ...], target: str) -> Action[str]:
    return Action(name, lambda s: s in sources, lambda _s: target)


_RECORD = ("pending", "stale", "saved")

# The record of one node. "stale" is a pending record older than PENDING_TTL: only
# ``expire_pending`` reads it as that, and every other write reads it as pending.
PEER_MODEL: Model[str] = Model(
    init=NONE,
    actions=[
        _peer_action("save", (NONE, *_RECORD), "saved"),
        _peer_action("save_pending", (NONE, *_RECORD), "pending"),
        _peer_action("confirm", _RECORD, "saved"),
        # Address or share list: the status stays.
        Action("update", lambda s: s in _RECORD, lambda s: s),
        _peer_action("remove", _RECORD, NONE),
        _peer_action("expire", ("stale",), NONE),
        # Time passes. No code applies this action.
        _peer_action("age", ("pending",), "stale"),
    ],
    edge_invariants={
        "only a save brings back a removed laptop": lambda before, name, after: (
            before != NONE or after == NONE or name in ("save", "save_pending")
        ),
    },
)


def _status(peer: PairedPeer | None, expiry: float | None) -> str:
    if peer is None:
        return NONE
    if not peer.pending:
        return "saved"
    old = expiry is not None and expiry - peer.pending_since >= PENDING_TTL
    return "stale" if old else "pending"


class PeerStore:
    """The record of one node in ``peers.json``, for one write.

    ``compare_and_set`` holds the file lock, so writers in other processes cannot drop each
    other's records. ``change`` makes the new record from the old one. ``written`` runs under
    the same lock after the write. ``before`` and ``after`` are the records it replaced and wrote.
    With ``expiry``, a pending record that is too old at that time reads as "stale".
    """

    def __init__(
        self,
        node: str,
        change: Callable[[PairedPeer | None], PairedPeer | None],
        *,
        expiry: float | None = None,
        written: Callable[[PairedPeer | None], None] | None = None,
    ) -> None:
        self._node = node
        self._change = change
        self._expiry = expiry
        self._written = written
        self.before: PairedPeer | None = None
        self.after: PairedPeer | None = None

    def load(self) -> str:
        """The status of the record."""
        return _status(load_peers().get(self._node), self._expiry)

    def compare_and_set(self, expected: str, new: str) -> bool:
        """Write the record if its status is still ``expected``."""
        with _peers_locked():
            peers = load_peers()
            old = peers.get(self._node)
            if _status(old, self._expiry) != expected:
                return False
            record = None if new == NONE else self._change(old)
            if _status(record, self._expiry) != new:
                msg = f"the record is {_status(record, self._expiry)}, the action says {new}"
                raise ValueError(msg)
            if record is None:
                del peers[self._node]
            else:
                peers[self._node] = record
            _write_peers(peers)
            self.before, self.after = old, record
            if self._written:
                self._written(old)
        return True


def _apply_peer(store_: PeerStore, action: str) -> bool:
    """Run one action of ``PEER_MODEL``. False when the status does not allow it."""
    machine = Machine(PEER_MODEL, store_)
    while True:
        try:
            machine.apply(action)
        except Refused:
            return False
        except Conflict:
            continue  # the same node changed between the read and the write
        return True


def save_peer(peer: PairedPeer) -> None:
    """Add or replace the record of ``peer.node``. Safe against a concurrent save."""

    def paired_again(_old: PairedPeer | None) -> None:
        gone = load_removed()
        if gone:
            with contextlib.suppress(ValueError):  # a record with no real certificate
                if gone.pop(peer.fingerprint, None) is not None:
                    _save_removed(gone)

    action = "save_pending" if peer.pending else "save"
    _apply_peer(PeerStore(peer.node, lambda _old: peer, written=paired_again), action)


def _write_peers(peers: dict[str, PairedPeer]) -> None:
    lan_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = _peers_file().with_suffix(".tmp")
    tmp.write_text(json.dumps([asdict(p) for p in peers.values()], indent=1))
    tmp.chmod(0o600)
    tmp.replace(_peers_file())


@dataclass(frozen=True)
class Removed:
    """A laptop this one removed: kept so the laptop is told why it is refused."""

    node: str
    name: str
    at: float
    by: str  # this laptop's host name when it removed the record


def _removed_file() -> Path:
    return lan_dir() / "removed.json"


def load_removed() -> dict[str, Removed]:
    """Removed laptops by certificate fingerprint."""
    try:
        raw = json.loads(_removed_file().read_text())
        return {fp: Removed(**v) for fp, v in raw.items()}
    except (OSError, ValueError, TypeError):
        return {}


def remove_peer(node: str, *, remember: bool = True) -> PairedPeer | None:
    """Delete the record of ``node``. With ``remember``, keep that it was removed here, so
    the laptop is told why it is refused. Returns the record, or None when there was none.
    """

    def keep(old: PairedPeer | None) -> None:
        if remember and old is not None:
            gone = load_removed()
            gone[old.fingerprint] = Removed(node, old.name, time.time(), host_name())
            _save_removed(gone)

    row = PeerStore(node, lambda _old: None, written=keep)
    _apply_peer(row, "remove")
    return row.before


def refusal(fp: str) -> str:
    """Why a laptop with certificate fingerprint ``fp`` is refused here, in words for
    the person who reads its sync status.
    """
    gone = load_removed().get(fp)
    if gone is None:
        return (
            f"{host_name()} has no record of this laptop. Connect it again "
            "(`cabildo connect`, or `cabildo pair` for a PIN)"
        )
    return (
        f"this laptop was removed on {gone.by} at {_clock(gone.at)}. "
        "Connect it again (`cabildo connect`, or `cabildo pair` for a PIN)"
    )


def update_peer(node: str, **changes: Any) -> PairedPeer | None:
    """Change fields of the record of ``node`` under the lock. Does nothing, and returns None,
    when the record is gone: a stale writer (an mDNS address update that started before a
    revoke) must never bring a removed laptop back.
    """
    row = PeerStore(node, lambda old: old and dataclasses.replace(old, **changes))
    _apply_peer(row, "update")
    return row.after


def confirm_peer(node: str) -> bool:
    """The laptop's first pull arrived: the pending record becomes a normal one."""
    row = PeerStore(node, lambda old: old and dataclasses.replace(old, pending_since=0.0))
    return _apply_peer(row, "confirm")


def expire_pending(now: float | None = None) -> list[str]:
    """Delete records that stayed pending for ``PENDING_TTL`` seconds. Returns their nodes."""
    t = now or time.time()
    return [
        node
        for node, peer in load_peers().items()
        if _status(peer, t) == "stale"
        and _apply_peer(PeerStore(node, lambda _old: None, expiry=t), "expire")
    ]


def _save_removed(gone: dict[str, Removed]) -> None:
    tmp = _removed_file().with_suffix(".tmp")
    tmp.write_text(json.dumps({fp: asdict(r) for fp, r in gone.items()}, indent=1))
    tmp.replace(_removed_file())


# --------------------------------------------------------------------------- #
# Pure pairing logic
# --------------------------------------------------------------------------- #
def new_pin() -> str:
    return f"{secrets.randbelow(10**6):06d}"


def tag(pin: str, role: str, fp_a: str, fp_b: str, nonce_a: str, nonce_b: str) -> str:
    """The HMAC that proves the PIN. ``role`` is ``"b"`` for the joiner, ``"a"`` for
    the answer, so one side's tag cannot be replayed as the other's.
    """
    key = hashlib.sha256(pin.encode()).digest()
    msg = f"cabildo-pair|{role}|{fp_a}|{fp_b}|{nonce_a}|{nonce_b}".encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


@dataclass(frozen=True, slots=True)
class WindowState:
    """One pairing window: ``open`` or why it ended, and the wrong PINs it has counted."""

    status: str = "open"  # "open", or a ``Closed.reason``
    fails: int = 0


def _end_window(name: str, reason: str) -> Action[WindowState]:
    return Action(name, lambda s: s.status == "open", lambda _s: WindowState(reason))


WINDOW_MODEL: Model[WindowState] = Model(
    init=WindowState(),
    actions=[
        Action(
            "wrong_pin",
            lambda s: s.status == "open" and s.fails < MAX_TRIES - 1,
            lambda s: WindowState("open", s.fails + 1),
        ),
        Action(
            "last_wrong_pin",
            lambda s: s.status == "open" and s.fails == MAX_TRIES - 1,
            lambda _s: WindowState("tries"),
        ),
        _end_window("consume", "used"),  # one laptop: only an open window can be consumed
        _end_window("expire", "expired"),
        _end_window("replace", "replaced"),
    ],
    terminal=lambda s: s.status != "open",
    edge_invariants={
        "an ended window stays ended": lambda before, _name, after: (
            before.status == "open" or after == before
        ),
    },
)


class WindowStore:
    """The state of the window ``w`` of ``pairing``, for one write.

    ``at``, ``node`` and ``name`` are kept with an ended window. The model does not see them.
    """

    def __init__(
        self, pairing: Pairing, w: Window, *, at: float, node: str = "", name: str = ""
    ) -> None:
        self._pairing = pairing
        self._window = w
        self._at = at
        self._node = node
        self._name = name

    def load(self) -> WindowState:
        """The state of the window."""
        with self._pairing._lock:
            return self._pairing._state(self._window)

    def compare_and_set(self, expected: WindowState, new: WindowState) -> bool:
        """Write ``new`` if the window is still as ``expected``, under the pairing lock."""
        p = self._pairing
        with p._lock:
            if p._state(self._window) != expected:
                return False
            if new.status == "open":
                p._fails = new.fails
            else:
                p._window = None
                ended = Closed(self._window.pin, new.status, self._at, self._node, self._name)
                p._closed = [*p._closed, ended][-p.KEEP_CLOSED :]
            return True


class Pairing:
    """The pairing window of the running daemon. Thread-safe; one window at a time."""

    KEEP_CLOSED = 8

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._window: Window | None = None
        self._fails = 0
        self._closed: list[Closed] = []

    def _state(self, w: Window) -> WindowState:
        """The state of ``w``. Caller holds the lock."""
        if self._window is w:
            return WindowState("open", self._fails)
        ended = next((c for c in reversed(self._closed) if c.pin == w.pin), None)
        # A window no longer kept ended long ago; only a newer one can have pushed it out.
        return WindowState(ended.reason if ended else "replaced")

    def _apply(
        self, w: Window, action: str, *, at: float, node: str = "", name: str = ""
    ) -> WindowState | None:
        """Run one action of ``WINDOW_MODEL`` on ``w``. None when the window does not allow it."""
        machine = Machine(WINDOW_MODEL, WindowStore(self, w, at=at, node=node, name=name))
        while True:
            try:
                return machine.apply(action)
            except Refused:
                return None
            except Conflict:
                continue  # another thread changed the window between the read and the write

    def open(self, now: float | None = None) -> Window:
        w = Window(
            pin=new_pin(),
            nonce=secrets.token_hex(16),
            expires_at=(now or time.time()) + PAIR_WINDOW,
        )
        while True:
            with self._lock:
                old = self._window
                if old is None:
                    self._window = w
                    self._fails = 0
                    return w
            self._apply(old, "replace", at=now or time.time())

    def live(self, now: float | None = None) -> Window | None:
        with self._lock:
            w = self._window
        if w is None or (now or time.time()) < w.expires_at:
            return w
        self._apply(w, "expire", at=w.expires_at)
        return None

    def fail(self, w: Window) -> int:
        """Count a wrong PIN against ``w``; the window closes at ``MAX_TRIES``.
        Returns the tries left (0 once closed).
        """
        now = time.time()
        after = self._apply(w, "wrong_pin", at=now) or self._apply(w, "last_wrong_pin", at=now)
        return MAX_TRIES - after.fails if after and after.status == "open" else 0

    def consume(self, w: Window, node: str, name: str = "") -> Closed | None:
        """Close ``w`` for the laptop that proved its PIN. Returns None when this caller
        is the first; else the record of the window that ended first. Two joiners with
        the same PIN therefore save one peer: the second one is told who used it.
        """
        if self._apply(w, "consume", at=time.time(), node=node, name=name):
            return None
        with self._lock:
            return next((c for c in reversed(self._closed) if c.pin == w.pin), None)

    def close(self, w: Window | None = None) -> None:
        """Close the window, or only ``w`` if it is still the live one."""
        with self._lock:
            current = self._window
        if current is not None and (w is None or current is w):
            self._apply(current, "consume", at=time.time())

    def last_closed(self) -> Closed | None:
        """The window that ended last, or None when none ever opened."""
        with self._lock:
            return self._closed[-1] if self._closed else None

    def used_pin(self, matches: Callable[[str], bool]) -> Closed | None:
        """The ended window whose PIN satisfies ``matches``, if it was used by a laptop."""
        with self._lock:
            return next(
                (c for c in reversed(self._closed) if c.reason == "used" and matches(c.pin)), None
            )


# --------------------------------------------------------------------------- #
# TLS
# --------------------------------------------------------------------------- #
def server_context(me: Identity, peers: dict[str, PairedPeer]) -> ssl.SSLContext:
    """Server side. A client cert is optional (a joiner has none yet) but, when
    sent, must be one of the paired certificates.
    """
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(me.cert_path, me.key_path)
    # Always ask for a certificate: a laptop that was removed (no peers left) must fail the
    # handshake like any other stranger, and then asks ``why`` without one.
    ctx.verify_mode = ssl.CERT_OPTIONAL
    if peers:
        ctx.load_verify_locations(cadata="".join(p.cert_pem for p in peers.values()))
    return ctx


def client_context(me: Identity, peer: PairedPeer | None) -> ssl.SSLContext:
    """Client side. With ``peer``, only its pinned certificate is accepted. Without,
    any certificate is accepted (pairing), and the PIN tag binds its fingerprint.
    """
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = False
    if peer is None:
        ctx.verify_mode = ssl.CERT_NONE
    else:
        ctx.load_cert_chain(me.cert_path, me.key_path)
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_verify_locations(cadata=peer.cert_pem)
    return ctx


def peer_fingerprint(sock: ssl.SSLSocket) -> str | None:
    der = sock.getpeercert(binary_form=True)
    return hashlib.sha256(der).hexdigest() if der else None


def send_line(sock: socket.socket, obj: dict[str, Any]) -> None:
    sock.sendall((json.dumps(obj) + "\n").encode())


def recv_line(sock: socket.socket) -> dict[str, Any] | None:
    buf = b""
    while b"\n" not in buf:
        chunk = sock.recv(65536)
        if not chunk:
            break
        buf += chunk
        if len(buf) > _RECV_CAP:
            return None
    line = buf.split(b"\n", 1)[0]
    try:
        obj = json.loads(line.decode()) if line else None
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def connect(me: Identity, host: str, port: int, peer: PairedPeer | None) -> ssl.SSLSocket:
    """A TLS connection to ``host:port``. With ``peer``, the server must present
    exactly its pinned certificate.
    """
    raw = socket.create_connection((host, port), timeout=_TIMEOUT)
    try:
        s = client_context(me, peer).wrap_socket(raw)
    except Exception:
        raw.close()
        raise
    s.settimeout(_TIMEOUT)
    if peer is not None and peer_fingerprint(s) != peer.fingerprint:
        s.close()
        raise ssl.SSLError("peer certificate does not match the paired one")
    return s


# --------------------------------------------------------------------------- #
# Pairing over the wire
# --------------------------------------------------------------------------- #
def answer_pair(
    me: Identity,
    pairing: Pairing,
    sock: ssl.SSLSocket,
    req: dict[str, Any],
    host: str,
    log: Callable[[str], None] = lambda _m: None,
) -> PairedPeer | None:
    """Server half (machine A). Returns the new peer on success.

    A malformed request is refused without touching the window. A wrong PIN counts
    one try, and the window closes after ``MAX_TRIES``; a right one closes it.
    """
    cert_b, nonce_b = str(req.get("cert") or ""), str(req.get("nonce") or "")
    node_b, name_b = str(req.get("node") or ""), str(req.get("name") or "")
    try:
        fp_b = fingerprint(cert_b)
    except ValueError:
        fp_b = ""
    if not (fp_b and nonce_b and node_b and int(req.get("port") or 0) > 0):
        send_line(sock, {"ok": False, "error": "malformed pair request"})
        return None
    w = pairing.live()
    if w is None:
        last = pairing.last_closed()
        why = (
            last.message
            if last is not None
            else "no pairing window is open on this laptop. Run `cabildo pair` on it to get a PIN"
        )
        log(f"lan: pair attempt from {host}: {why}")
        send_line(sock, {"ok": False, "error": why})
        return None
    send_line(
        sock,
        {"ok": True, "node": me.node, "cert": me.cert_pem, "nonce": w.nonce, "name": host_name()},
    )
    proof = recv_line(sock) or {}
    got = str(proof.get("tag") or "")
    want = tag(w.pin, "b", me.fingerprint, fp_b, w.nonce, nonce_b)
    if not hmac.compare_digest(got, want):
        # An old PIN that a laptop already used is not a typo: say who used it.
        old = pairing.used_pin(
            lambda pin: hmac.compare_digest(
                got, tag(pin, "b", me.fingerprint, fp_b, w.nonce, nonce_b)
            )
        )
        if old is not None:
            log(f"lan: pair attempt from {host}: {old.message}")
            send_line(sock, {"ok": False, "error": old.message})
            return None
        left = pairing.fail(w)
        log(f"lan: pair attempt from {host}: wrong PIN, {left} tries left")
        hint = "check the 6 digits shown on this laptop" if left else "ask for a new PIN"
        send_line(sock, {"ok": False, "error": f"wrong PIN ({left} tries left): {hint}"})
        return None
    # Close the window first: of two laptops with the same PIN, only one gets past here.
    taken = pairing.consume(w, node_b, name_b or host)
    if taken is not None:
        log(f"lan: pair attempt from {host}: {taken.message}")
        send_line(sock, {"ok": False, "error": taken.message})
        return None
    peer = PairedPeer(
        node=node_b,
        host=host,
        port=int(req.get("port") or 0),
        cert_pem=cert_b,
        paired_at=time.time(),
        name=name_b,
        pending_since=time.time(),
    )
    # Save before the final "ok": B syncs as soon as it reads it, and A must know B by then.
    # The record is pending: B's first pull confirms it, and without that pull (the "ok" was
    # lost, so B saved nothing) it expires. A and B end with each other, or with neither.
    save_peer(peer)
    send_line(sock, {"ok": True, "tag": tag(w.pin, "a", me.fingerprint, fp_b, w.nonce, nonce_b)})
    return peer


def join(me: Identity, host: str, port: int, pin: str, my_port: int) -> PairedPeer:
    """Client half (machine B). Raises ``PairError`` with a reason on failure."""
    nonce_b = secrets.token_hex(16)
    try:
        s = connect(me, host, port, None)
    except OSError as e:
        raise Unreachable(f"cannot reach {host}:{port}: {e}") from e
    with s:
        fp_a_seen = peer_fingerprint(s) or ""
        send_line(
            s,
            {
                "op": "pair",
                "proto": PROTO,
                "node": me.node,
                "port": my_port,
                "cert": me.cert_pem,
                "nonce": nonce_b,
                "name": host_name(),
            },
        )
        hello = recv_line(s) or {}
        if not hello.get("ok"):
            raise PairError(str(hello.get("error") or "no answer"))
        cert_a, node_a = str(hello.get("cert") or ""), str(hello.get("node") or "")
        if not node_a:
            raise PairError("the other machine sent no node id")
        if fingerprint(cert_a) != fp_a_seen:
            raise PairError("certificate sent does not match the TLS certificate")
        nonce_a = str(hello.get("nonce") or "")
        send_line(s, {"tag": tag(pin, "b", fp_a_seen, me.fingerprint, nonce_a, nonce_b)})
        done = recv_line(s) or {}
        if not done.get("ok"):
            raise PairError(str(done.get("error") or "refused"))
        want = tag(pin, "a", fp_a_seen, me.fingerprint, nonce_a, nonce_b)
        if not hmac.compare_digest(str(done.get("tag") or ""), want):
            raise PairError("the other machine could not prove the PIN")
    peer = PairedPeer(
        node=node_a,
        host=host,
        port=port,
        cert_pem=cert_a,
        paired_at=time.time(),
        name=str(hello.get("name") or ""),
    )
    save_peer(peer)
    return peer


class PairError(Exception):
    """Pairing failed; the message says why, in words for the user."""


class Unreachable(PairError):
    """Nothing answered at that address; the PIN was not used."""
