"""Message sync between machines: the daemon's LAN service and the pull pieces
``wan.py`` shares.

The daemon runs ``Service`` (see ``start_service``): a TLS server and a pull loop
over the machines paired with ``request("pair")`` (pairing and TLS live in
``pair.py``). Each side pulls the other's messages; nothing writes to a peer's
bus directly.

Messages carry a global ``guid`` (see ``store.post_message``). A pulled row is
inserted only if its guid is new, stamped with its provenance, keeping the
original guid and ``created_at`` so a message that hops A->B->C merges once.

``run_server``, ``pull_from_peer`` and ``select_outbound`` are the older plain
TCP pull used by ``wan.py`` over a tunnel. Stdlib only.
"""

from __future__ import annotations

import dataclasses
import json
import os
import socket
import ssl
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import cloud, store

# Wire version of the plain TCP pull wan.py uses. Bumped only on an incompatible
# change to the pull request/response shape; servers refuse pulls at other protos.
PROTO = 1
PULL_LIMIT = 300
_CONN_TIMEOUT = 5.0
_RECV_CAP = 16 * 1024 * 1024  # a pull response is bounded by PULL_LIMIT rows


# --------------------------------------------------------------------------- #
# Node identity — a stable per-machine id so a peer can tell "me" from a real
# peer's beacon and key its per-peer sync cursor. Lives beside the bus.
# --------------------------------------------------------------------------- #
def _node_file() -> Path:
    return store.home() / "lan.json"


def node_id() -> str:
    p = _node_file()
    try:
        nid = json.loads(p.read_text()).get("node")
        if nid:
            return str(nid)
    except Exception:
        pass
    nid = uuid.uuid4().hex
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"node": nid}))
    except Exception:
        pass
    return nid


# --------------------------------------------------------------------------- #
# Pure sync logic (no sockets) — the testable core.
# --------------------------------------------------------------------------- #
_MSG_COLS = (
    "id, guid, created_at, from_session, from_handle, topic, to_session, to_role, reply_to, "
    "project, body, urgent"
)
_MSG_FIELDS = tuple(c.strip() for c in _MSG_COLS.split(","))


def select_outbound(
    conn, project: str, since: int, limit: int = PULL_LIMIT
) -> tuple[list[dict[str, Any]], int]:
    """Rows on this bus belonging to `project` with id > since, plus the highest
    id scanned.

    The scanned-max is returned even for rows filtered out by project, so the
    puller advances its cursor past them and never re-scans them. Origin is not
    filtered: a message relayed from a third peer is served onward too, and guid
    dedup keeps it single on the receiver.
    """
    key = cloud.project_key(project)
    rows = conn.execute(
        f"SELECT {_MSG_COLS} FROM messages WHERE id>? ORDER BY id LIMIT ?",
        (since, limit),
    ).fetchall()
    out: list[dict[str, Any]] = []
    max_id = since
    for r in rows:
        max_id = r["id"]
        if cloud.message_project(r["topic"], r["project"]) != key:
            continue
        d = dict(r)
        d["urgent"] = bool(d["urgent"])
        out.append(d)
    return out, max_id


def _accept_room(conn, topic: str) -> bool:
    """A post of ``topic`` came from a paired laptop, which sends only the posts of rooms that
    are ``shared`` there (and ``proj:`` channels). Make the room ``shared`` here too, so the
    replies travel back. Returns False, and changes nothing, when a ``local`` room of that name
    already holds posts written on this laptop: its owner did not choose to share them.
    """
    from . import rooms as room_scope

    if topic.startswith(("proj:", "ws:")):
        return True  # the name decides the scope of these
    if topic == store.DEFAULT_TOPIC:
        return True  # #general is shared only by [chat] share_general, never by a peer
    if room_scope.apply(conn, topic, "peer_post", now=time.time()):
        return True
    ch = store.channel(conn, topic)
    return ch is not None and ch.scope != "local"  # the name decides any other scope


def refusal_text(topic: str, posts: int) -> str:
    """Why posts of ``topic`` were not merged, and what to do about it."""
    return (
        f"#{topic}: {posts} post(s) not merged. A local room of that name holds posts written "
        f'on this laptop. Share it with join_topic("{topic}", scope="shared"), or rename one '
        "of the two rooms"
    )


def merge_incoming(
    conn,
    rows: list[dict[str, Any]],
    *,
    provenance: str = "lan",
    refused: dict[str, int] | None = None,
) -> int:
    """Insert peer rows not already present (dedup by guid), stamped with
    ``provenance`` (``'lan'`` for the local wire, ``'wan'`` for a tunnelled peer),
    keeping their original guid + created_at so identity and ordering survive the
    hop. Returns the count newly inserted.

    From a ``'lan'`` peer, a post of a room makes that room ``shared`` here (see
    ``_accept_room``). Posts of a room that is refused are skipped; ``refused``, when given,
    receives the count per room.
    """
    if not rows:
        return 0
    accepted: dict[str, bool] = {}
    guids = [r.get("guid") for r in rows if r.get("guid")]
    have: set[str] = set()
    if guids:
        qs = ",".join("?" * len(guids))
        have = {
            g for (g,) in conn.execute(f"SELECT guid FROM messages WHERE guid IN ({qs})", guids)
        }
    n = 0
    for r in rows:
        g = r.get("guid")
        if not g or g in have:
            continue
        topic, to_session, to_role = r.get("topic"), r.get("to_session"), r.get("to_role")
        if sum(bool(x) for x in (topic, to_session, to_role)) != 1:
            continue  # exactly one address must be set; skip malformed
        if topic and provenance == "lan":
            if topic not in accepted:
                accepted[topic] = _accept_room(conn, topic)
            if not accepted[topic]:
                if refused is not None:
                    refused[topic] = refused.get(topic, 0) + 1
                have.add(g)
                continue
        store.post_message(
            conn,
            from_session=r.get("from_session") or f"{provenance}:unknown",
            from_handle=r.get("from_handle"),
            body=r.get("body") or "",
            topic=topic,
            to_session=to_session,
            to_role=to_role or None,
            reply_to=r.get("reply_to"),
            project=r.get("project"),
            urgent=bool(r.get("urgent")),
            provenance=provenance,
            guid=g,
            created_at=r.get("created_at"),
        )
        have.add(g)
        n += 1
    return n


# --------------------------------------------------------------------------- #
# Wire framing — one JSON object per line over TCP.
# --------------------------------------------------------------------------- #
def _send_line(sock: socket.socket, obj: dict) -> None:
    sock.sendall((json.dumps(obj) + "\n").encode())


def _recv_line(sock: socket.socket) -> dict | None:
    buf = b""
    while b"\n" not in buf:
        chunk = sock.recv(65536)
        if not chunk:
            break
        buf += chunk
        if len(buf) > _RECV_CAP:
            break
    line = buf.split(b"\n", 1)[0]
    if not line:
        return None
    try:
        return json.loads(line.decode())
    except Exception:
        return None


def handle_pull(conn, req: dict, project: str, secret: str | None) -> dict:
    """Serve one pull request read-only. Refuses wrong proto, a bad secret, or a
    request for a project this server is not sharing.
    """
    if req.get("proto") != PROTO:
        return {"ok": False, "error": "proto"}
    if secret and req.get("secret") != secret:
        return {"ok": False, "error": "unauthorized"}
    if cloud.project_key(req.get("project") or "") != cloud.project_key(project):
        return {"ok": False, "error": "project"}
    since = int(req.get("since") or 0)
    msgs, max_id = select_outbound(conn, project, since, PULL_LIMIT)
    return {"ok": True, "messages": msgs, "max_id": max_id, "node": node_id()}


# --------------------------------------------------------------------------- #
# Sockets — server (serves rows), client (pulls rows).
# --------------------------------------------------------------------------- #
def open_server_socket(port: int = 0) -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    # Bind all interfaces on purpose: LAN peers connect from other hosts on the
    # subnet. The pull handshake is project-scoped and optionally secret-gated.
    s.bind(("0.0.0.0", port))  # noqa: S104
    s.listen(16)
    return s


def run_server(
    sock: socket.socket,
    project: str,
    conn_factory: Callable[[], Any],
    secret: str | None,
    stop: threading.Event,
) -> None:
    """Accept loop: one pull per connection, served from a fresh connection so
    the socket thread never shares a sqlite handle. Best-effort — a bad client
    never takes the server down.
    """
    sock.settimeout(0.5)
    while not stop.is_set():
        try:
            client, _ = sock.accept()
        except TimeoutError:
            continue
        except OSError:
            break
        try:
            client.settimeout(_CONN_TIMEOUT)
            req = _recv_line(client)
            if req and req.get("op") == "pull":
                conn = conn_factory()
                try:
                    resp = handle_pull(conn, req, project, secret)
                finally:
                    conn.close()
                _send_line(client, resp)
        except Exception:
            pass
        finally:
            client.close()


def pull_from_peer(
    host: str, port: int, project: str, since: int, secret: str | None, node: str
) -> tuple[list[dict[str, Any]], int, str | None]:
    """Pull a peer's project rows newer than `since`. Returns
    (rows, max_id, peer_node); on any failure returns ([], since, None) so the
    cursor holds and we retry later. `peer_node` is the serving peer's node id
    (handle_pull echoes it), which lets a caller detect a peer that restarted its
    DB and reset the per-peer cursor rather than stall above the new ids.
    """
    try:
        with socket.create_connection((host, port), timeout=_CONN_TIMEOUT) as s:
            s.settimeout(_CONN_TIMEOUT)
            _send_line(
                s,
                {
                    "op": "pull",
                    "proto": PROTO,
                    "project": project,
                    "since": since,
                    "secret": secret,
                    "node": node,
                },
            )
            resp = _recv_line(s)
    except OSError:
        return [], since, None
    if not resp or not resp.get("ok"):
        return [], since, None
    return resp.get("messages") or [], int(resp.get("max_id") or since), resp.get("node")


# --------------------------------------------------------------------------- #
# Paired sync: the daemon's LAN service (see pair.py for pairing and TLS).
# Whole bus, every paired peer, mutual TLS. A peer pulls on a 5 s floor, and
# right away when the other side sends a nudge after a new local message.
# --------------------------------------------------------------------------- #
SYNC_INTERVAL = 5.0
# A record younger than this is never dropped because the other laptop refused it: ``connect``
# and a pairing write the two records a few seconds apart. Less than ``pair.PENDING_TTL``.
DROP_GRACE = 60.0
_WATCH_INTERVAL = 0.5
# The daemon's own session (daemon.DAEMON_SESSION). Its DMs are results for
# local agents, and a pair result holds a live PIN: never served to a peer.
_DAEMON_SESSION = "daemon"


def lan_settings() -> dict[str, Any]:
    """The ``[lan]`` table of the machine-wide ``~/.cabildo/config.toml``."""
    from . import config

    t = config._read(config._global_path()).get("lan")
    return t if isinstance(t, dict) else {}


def select_all(
    conn,
    since: int,
    exclude: set[str],
    peer: str,
    share: frozenset[str] = frozenset(),
    limit: int = PULL_LIMIT,
    general: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Rows with id > since that machine ``peer`` may receive, plus the highest id
    scanned. Only rows born on this machine are served (no relaying, no echo).

    What a peer gets, and nothing else:

    - a post in a ``shared`` channel, always;
    - a DM whose recipient is one of ``peer``'s own agents (stored here as
      ``client='lan:<peer>'``): DMs between two local agents stay home;
    - a post in a ``project`` channel when ``peer`` has an agent in that project, or
      the project is in ``share`` (``[lan] share``): the same repo open on both machines.

    A post in a ``local`` channel never leaves. The channel's ``scope`` column
    decides, never its name (docs/channels.md).

    ``general`` names a room to send as if it were ``shared`` (``[chat] share_general``).

    ``exclude`` (``[lan] exclude``) still withholds project channels and DMs of a
    project. The daemon's own DMs never leave (a pair result holds a live PIN).
    The stored ``project`` path becomes its project key: paths differ between
    machines, repo names do not.
    """
    client = store.REMOTE_PREFIX + peer
    their_agents: set[str] = set()
    their_projects: set[str] = set()
    for r in conn.execute(
        "SELECT session_id, project_name FROM sessions WHERE client=?", (client,)
    ):
        their_agents.add(r["session_id"])
        if r["project_name"]:
            their_projects.add(cloud.project_key(r["project_name"]))
    rows = conn.execute(
        f"SELECT {_MSG_COLS}, provenance FROM messages WHERE id>? ORDER BY id LIMIT ?",
        (since, limit),
    ).fetchall()
    channels = {
        c["name"]: (c["scope"], c["project"])
        for c in conn.execute("SELECT name, scope, project FROM topics")
    }
    out: list[dict[str, Any]] = []
    max_id = since
    for r in rows:
        max_id = r["id"]
        if r["provenance"] != "local" or r["from_session"] == _DAEMON_SESSION:
            continue
        topic = r["topic"]
        key = cloud.message_project(topic, r["project"])
        if r["to_session"]:
            if r["to_session"] not in their_agents or (key and key in exclude):
                continue
        elif r["to_role"]:
            # A question belongs to its project: same gate as a project channel.
            if not key or key in exclude or not (key in their_projects or key in share):
                continue
        else:
            # A post to a name with no topics row (never joined here) falls back to
            # the scope its name would get on creation.
            scope, project = channels.get(topic) or store.implied_scope(str(topic))
            if general is not None and topic == general:
                scope = "shared"
            if scope == "project":
                name = cloud.project_key(project) if project else None
                if not name or name in exclude or not (name in their_projects or name in share):
                    continue
            elif scope != "shared":
                continue
            # a shared post belongs to the channel, never to its sender's project.
        d = {k: r[k] for k in _MSG_FIELDS}
        d["urgent"] = bool(d["urgent"])
        d["project"] = key
        out.append(d)
    return out, max_id


def peer_share(peer: Any, default: list[str]) -> frozenset[str]:
    """The share list of ``peer`` (a ``PairedPeer`` or None), as project keys."""
    names = default if peer is None or peer.share is None else peer.share
    return frozenset(cloud.project_key(p) for p in names)


def receives(
    conn,
    peer: str,
    share: frozenset[str] = frozenset(),
    exclude: set[str] | frozenset[str] = frozenset(),
    general: str | None = None,
) -> tuple[list[str], list[str]]:
    """What machine ``peer`` gets from this one, as (rooms, projects), sorted.

    Rooms are the ``shared`` channels (plus ``general``). Projects are those with an agent on
    ``peer`` and those in ``share``, less ``exclude``. This is the rule ``select_all`` applies
    to each post, listed without reading any post.
    """
    their_projects = {
        cloud.project_key(r["project_name"])
        for r in conn.execute(
            "SELECT project_name FROM sessions WHERE client=?", (store.REMOTE_PREFIX + peer,)
        )
        if r["project_name"]
    }
    rooms = {
        r["name"]
        for r in conn.execute("SELECT name FROM topics WHERE scope='shared'")
        if not r["name"].startswith("ws:")
    }
    if general is not None:
        rooms.add(general)
    projects = (their_projects | set(share)) - set(exclude)
    return sorted(rooms), sorted(projects)


@dataclasses.dataclass(frozen=True)
class SyncStatus:
    """The last pull from one paired peer, kept for ``cabildo doctor``."""

    at: float
    pulled: int  # rows the peer sent
    merged: int  # rows that were new here (the rest were already known)
    cursor: int  # the peer's last message id we have consumed
    error: str = ""
    refused: list[str] = dataclasses.field(default_factory=list)  # rooms whose posts were skipped


def _status_path() -> Path:
    return store.home() / "lan" / "status.json"


def load_status() -> dict[str, SyncStatus]:
    try:
        raw = json.loads(_status_path().read_text())
        return {node: SyncStatus(**v) for node, v in raw.items()}
    except (OSError, ValueError, TypeError):
        return {}


def save_status(status: dict[str, SyncStatus]) -> None:
    path = _status_path()
    tmp = path.with_suffix(".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps({n: dataclasses.asdict(v) for n, v in status.items()}))
        tmp.replace(path)
    except OSError:
        pass


class Service:
    """TLS server + pull loop for paired peers, run inside the daemon."""

    def __init__(self, me: Any, port: int, log: Callable[[str], None]) -> None:
        from . import pair

        self.me = me
        self.port = port
        self.log = log
        self.pairing = pair.Pairing()
        self.stop = threading.Event()
        self.wake = threading.Event()
        self._sock: socket.socket | None = None
        self.mdns: Any = None

    def exclude(self) -> set[str]:
        return {cloud.project_key(p) for p in lan_settings().get("exclude") or []}

    def share(self, peer: Any = None) -> frozenset[str]:
        """Projects sent to ``peer`` besides the ones it has an agent in: its own list when it
        has one, else the machine-wide ``[lan] share``.
        """
        return peer_share(peer, lan_settings().get("share") or [])

    def general(self) -> str | None:
        """The room to send as ``shared`` because ``[chat] share_general`` is on."""
        from . import config

        return (config.chat_room() or store.DEFAULT_TOPIC) if config.share_general() else None

    def start(self) -> bool:
        try:
            self._sock = open_server_socket(self.port)
        except OSError as e:
            self.log(f"lan: cannot listen on tcp/{self.port}: {e}")
            return False
        # Port 0 lets the system pick; mDNS tells the peers which one it is.
        self.port = self._sock.getsockname()[1]
        try:
            from . import mdns

            self.mdns = mdns.Mdns(self.me.node, self.port, on_seen=self._on_seen)
        except Exception as e:  # discovery is a convenience; sync works without it
            self.log(f"lan: mDNS off: {type(e).__name__}: {e}")
        for fn in (self._serve, self._pull_loop, self._watch):
            threading.Thread(target=fn, daemon=True).start()
        return True

    def _on_seen(self, seen: Any) -> None:
        """A paired machine announced a new address or port: store it."""
        from . import pair

        peer = pair.load_peers().get(seen.node)
        if peer is None or (peer.host, peer.port) in {(h, seen.port) for h in seen.hosts}:
            return
        # Anyone can announce a paired node id. Save the address only after the
        # pinned certificate answers there, so a forged one cannot break the sync.
        for host in seen.hosts:
            try:
                with pair.connect(self.me, host, seen.port, peer):
                    pass
            except (OSError, ValueError):
                continue
            pair.update_peer(peer.node, host=host, port=seen.port)
            self.log(f"lan: {seen.node[:8]} moved to {host}:{seen.port}")
            self.wake.set()
            return

    def open_pairing(self) -> Any:
        """Open a pairing window and announce it until it closes."""
        w = self.pairing.open()
        if self.mdns is not None:
            self.mdns.set_pairing(True)

            def close_when_done() -> None:
                while self.pairing.live() is w and not self.stop.wait(1.0):
                    pass
                # A newer window owns the flag now; a stopped daemon has no zeroconf.
                if self.pairing.live() is None and not self.stop.is_set():
                    self.mdns.set_pairing(False)

            threading.Thread(target=close_when_done, daemon=True).start()
        return w

    def close(self) -> None:
        self.stop.set()
        self.wake.set()
        service_file().unlink(missing_ok=True)
        if self.mdns is not None:
            self.mdns.close()
        if self._sock is not None:
            self._sock.close()

    # server ------------------------------------------------------------- #
    def _serve(self) -> None:
        sock = self._sock
        if sock is None:
            return
        sock.settimeout(0.5)
        while not self.stop.is_set():
            try:
                raw, addr = sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._one, args=(raw, addr[0]), daemon=True).start()

    def _one(self, raw: socket.socket, host: str) -> None:
        from . import pair

        try:
            raw.settimeout(_CONN_TIMEOUT)
            peers = pair.load_peers()
            with pair.server_context(self.me, peers).wrap_socket(raw, server_side=True) as s:
                req = pair.recv_line(s) or {}
                if not req:
                    return  # a probe that connected and closed (the address check)
                op = req.get("op")
                if op == "pair":
                    peer = pair.answer_pair(self.me, self.pairing, s, req, host, self.log)
                    if peer is not None:
                        self.log(f"lan: paired with {peer.node[:8]} at {host}")
                        self.wake.set()
                    return
                fp = pair.peer_fingerprint(s)
                known = {p.fingerprint: p for p in peers.values()}
                if op == "why":
                    # A laptop the TLS layer refused asks, without a certificate, why.
                    asked = str(req.get("fp") or "")
                    msg = None if asked in known else pair.refusal(asked)
                    pair.send_line(
                        s,
                        {"ok": msg is None, "error": msg or "", "code": pair.NOT_PAIRED}
                        if msg
                        else {"ok": True},
                    )
                    return
                if fp not in known:
                    pair.send_line(
                        s,
                        {"ok": False, "error": pair.refusal(fp or ""), "code": pair.NOT_PAIRED},
                    )
                    return
                if op == "pull":
                    if known[fp].pending:
                        pair.confirm_peer(known[fp].node)  # the joiner's first pull
                    since = int(req.get("since") or 0)
                    conn = store.connect()
                    try:
                        exclude = self.exclude()
                        msgs, max_id = select_all(
                            conn,
                            since,
                            exclude,
                            known[fp].node,
                            self.share(known[fp]),
                            general=self.general(),
                        )
                        top = conn.execute("SELECT COALESCE(MAX(id),0) FROM messages").fetchone()
                        sessions = store.export_sessions(conn, exclude)
                        # claims go by the same project rule as posts of project channels
                        _, projects = receives(conn, known[fp].node, self.share(known[fp]), exclude)
                        held = store.export_claims(conn, frozenset(projects))
                    finally:
                        conn.close()
                    pair.send_line(
                        s,
                        {
                            "ok": True,
                            "messages": msgs,
                            "max_id": max_id,
                            "top": int(top[0]),
                            "sessions": sessions,
                            "claims": held,
                        },
                    )
                elif op == "nudge":
                    self.wake.set()
                    pair.send_line(s, {"ok": True})
        except Exception as e:
            self.log(f"lan: connection from {host}: {type(e).__name__}: {e}")
        finally:
            raw.close()

    # client ------------------------------------------------------------- #
    def _cursor_path(self) -> Path:
        from . import pair

        return pair.lan_dir() / "cursor.json"

    def _pull_loop(self) -> None:
        while not self.stop.is_set():
            self.wake.wait(SYNC_INTERVAL)
            self.wake.clear()
            if self.stop.is_set():
                break
            try:
                self.sync_once()
            except Exception as e:
                self.log(f"lan: sync: {type(e).__name__}: {e}")

    def sync_once(self) -> int:
        """Pull from every paired peer once. Returns messages merged."""
        from . import pair

        try:
            cur: dict[str, int] = json.loads(self._cursor_path().read_text())
        except (OSError, ValueError):
            cur = {}
        status = load_status()
        merged = 0
        for node in pair.expire_pending():
            self.log(f"lan: {node[:8]} never confirmed its pairing; the record is removed")
        for peer in pair.load_peers().values():
            since = int(cur.get(peer.node, 0))
            try:
                with pair.connect(self.me, peer.host, peer.port, peer) as s:
                    pair.send_line(s, {"op": "pull", "proto": pair.PROTO, "since": since})
                    resp = pair.recv_line(s) or {}
            except (OSError, ValueError) as e:
                text, refused = self._why_failed(peer, e)
                status[peer.node] = SyncStatus(time.time(), 0, 0, since, text)
                if refused:
                    self._drop(peer)
                continue
            if not resp.get("ok"):
                err = str(resp.get("error") or "refused")
                status[peer.node] = SyncStatus(time.time(), 0, 0, since, err)
                if resp.get("code") == pair.NOT_PAIRED:
                    self._drop(peer)
                continue
            if int(resp.get("top") or 0) < since:
                cur[peer.node] = 0  # the peer's bus was reset; start over, guid dedup
                status[peer.node] = SyncStatus(time.time(), 0, 0, 0, "peer bus was reset")
                continue
            rows = resp.get("messages") or []
            got = 0
            skipped: dict[str, int] = {}
            conn = store.connect()
            try:
                if rows:
                    got = merge_incoming(conn, rows, refused=skipped)
                    conn.commit()
                # Only an answer that carries the key replaces the list: an older
                # peer without it must not wipe what we know.
                if isinstance(resp.get("sessions"), list):
                    store.replace_remote_sessions(conn, peer.node, resp["sessions"])
                if isinstance(resp.get("claims"), list):
                    store.replace_remote_claims(conn, peer.node, peer.label, resp["claims"])
            finally:
                conn.close()
            merged += got
            cur[peer.node] = int(resp.get("max_id") or since)
            notes = [refusal_text(t, n) for t, n in skipped.items()]
            status[peer.node] = SyncStatus(
                time.time(), len(rows), got, cur[peer.node], refused=notes
            )
            for note in notes:
                self.log(f"lan: {peer.label}: {note}")
            if rows:
                note = "" if got else " (all already known)"
                self.log(f"lan: {peer.node[:8]}: pulled {len(rows)}, merged {got}{note}")
        self._cursor_path().write_text(json.dumps(cur))
        save_status(status)
        conn = store.connect()
        try:
            store.prune_remote_sessions(conn)
            store.prune_remote_claims(conn, set(pair.load_peers()))
        finally:
            conn.close()
        return merged

    def _drop(self, peer: Any) -> None:
        """The other laptop has no record of this one: remove its record here too, so both
        laptops end with neither. It comes back only through a new connect.
        """
        from . import pair

        if time.time() - peer.paired_at < DROP_GRACE:
            return  # just written: the other laptop may be about to write its record of us
        if pair.remove_peer(peer.node, remember=False) is not None:
            self.log(f"lan: {peer.label} does not know this laptop; its record is removed here")

    def _why_failed(self, peer: Any, exc: Exception) -> tuple[str, bool]:
        """The status text of a failed pull, and whether the other laptop refused us. The TLS
        layer refuses a stranger before any message: the other laptop answers a
        certificate-less ``why`` with the reason it has no record of us.
        """
        from . import pair

        text = f"unreachable: {exc}"
        # A refusal of the certificate can also arrive as a reset: the other laptop closes
        # the connection while our "pull" is still unread.
        if not isinstance(exc, (ssl.SSLError, ConnectionResetError, BrokenPipeError)):
            return text, False
        try:
            with pair.connect(self.me, peer.host, peer.port, None) as s:
                pair.send_line(s, {"op": "why", "proto": pair.PROTO, "fp": self.me.fingerprint})
                ans = pair.recv_line(s) or {}
        except (OSError, ValueError):
            return text, False
        if ans.get("ok") or not ans.get("error"):
            return text, False
        return f"refused by {peer.label}: {ans['error']}", ans.get("code") == pair.NOT_PAIRED

    def _watch(self) -> None:
        """Nudge paired peers when a local message is written."""
        from . import pair

        conn = store.connect()
        try:
            last = conn.execute(
                "SELECT COALESCE(MAX(id),0) FROM messages WHERE provenance='local'"
            ).fetchone()[0]
            while not self.stop.wait(_WATCH_INTERVAL):
                top = conn.execute(
                    "SELECT COALESCE(MAX(id),0) FROM messages WHERE provenance='local'"
                ).fetchone()[0]
                if top <= last:
                    continue
                last = top
                for peer in pair.load_peers().values():
                    try:
                        with pair.connect(self.me, peer.host, peer.port, peer) as s:
                            pair.send_line(s, {"op": "nudge", "proto": pair.PROTO})
                            pair.recv_line(s)
                    except (OSError, ValueError):
                        pass
        finally:
            conn.close()


def service_file() -> Path:
    """Where the running service writes its port, for ``cabildo machines identity``."""
    return store.home() / "lan" / "service.json"


def live_port() -> int | None:
    """The LAN port of the daemon that runs now, read from its service file, or None. A file
    that a stopped daemon left behind is ignored (its pid is gone).
    """
    try:
        info = json.loads(service_file().read_text())
        os.kill(int(info["pid"]), 0)
        return int(info["port"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


# The daemon's running service, for the ``pair`` action. None outside the daemon.
SERVICE: Service | None = None


def start_service(log: Callable[[str], None]) -> Service | None:
    """Start the LAN service unless ``[lan] enabled = false`` or there is no openssl."""
    global SERVICE
    from . import pair

    cfg = lan_settings()
    if cfg.get("enabled") is False:
        return None
    me = pair.load_identity()
    if me is None:
        log("lan: off (no openssl to make a certificate)")
        return None
    svc = Service(me, int(cfg.get("port") or 0), log)
    if not svc.start():
        return None
    SERVICE = svc
    service_file().parent.mkdir(parents=True, exist_ok=True)
    service_file().write_text(json.dumps({"pid": os.getpid(), "port": svc.port, "node": me.node}))
    log(f"lan: node {me.node[:8]} on tcp/{svc.port}, {len(pair.load_peers())} paired peer(s)")
    return svc
