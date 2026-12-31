"""Replay the traces of a model against the code that runs it (MACHINE-1).

For every move of the model the code must do it and land in the state the model says. For every
state, each action the model does not allow there must be refused and must change nothing.
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
import time
from collections.abc import Callable, Hashable

from musil import Model, explore
from musil.conformance import generate_traces, replay, replay_store
from musil.machine import Refused

from cabildo import claims, grants, intents, lan, pair, rooms, store, wan


def assert_conforms[R, S: Hashable](
    model: Model[S],
    *,
    fresh: Callable[[], R],
    apply: Callable[[R, str], bool],
    project: Callable[[R], S],
    environment: frozenset[str] = frozenset(),
) -> None:
    """Fail when the code and ``model`` differ.

    ``fresh`` empties the real state and returns a handle to it. ``apply`` runs one action and
    returns False when the code refused it. ``environment`` names the actions no code applies.
    """
    assert project(fresh()) == model.init

    def step(real: R | None, name: str) -> R | None:
        real = fresh() if real is None else real
        assert apply(real, name), f"the code refused {name}"
        return real

    # start=None: replay compares it with the initial state before the first move
    result = replay(
        generate_traces(model, cover="edges"),
        step_fn=step,
        project=lambda real: model.init if real is None else project(real),
        start=None,
    )
    assert result.ok, str(result)

    graph = explore(model)
    names = {action.name for action in model.actions} - environment
    for trace in generate_traces(model, cover="states"):
        state = trace[-1].state
        for name in sorted(names - {action for action, _ in graph.edges[state]}):
            real = fresh()
            for move in trace[1:]:
                assert apply(real, move.action)
            assert not apply(real, name), f"the code allowed {name} in {state}"
            assert project(real) == state, f"a refused {name} changed {state}"


def test_the_grant_code_conforms_to_its_model(conn):
    key = grants.GrantKey.of("alpha", "project", "beta", "send")

    def fresh() -> sqlite3.Connection:
        conn.execute("DELETE FROM grants")
        conn.commit()
        return conn

    def apply(db: sqlite3.Connection, name: str) -> bool:
        row = db.execute("SELECT id FROM grants").fetchone()
        try:
            if row is not None and name in ("grant", "deny", "revoke"):
                grants.decide(db, row["id"], name, by="human")
            else:
                grants.apply(db, key, name, requested_by="s1")
        except Refused:
            return False
        return True

    def project(db: sqlite3.Connection) -> str:
        row = db.execute("SELECT status FROM grants").fetchone()
        return row["status"] if row else grants.NONE

    assert_conforms(grants.MODEL, fresh=fresh, apply=apply, project=project)


def test_the_intent_code_conforms_to_its_model(conn):
    def queue(project: str) -> int:
        return store.request_intent(
            conn, from_session="s1", from_handle=None, project=project, action="push", params={}
        )

    def fresh() -> int:
        conn.execute("DELETE FROM intents")
        conn.commit()
        return queue("alpha")

    def toggle(worker: str, action: str, lane: str) -> None:
        """Add or delete the running row that blocks the row under test."""
        if conn.execute("DELETE FROM intents WHERE worker=?", (worker,)).rowcount == 0:
            conn.execute(
                "UPDATE intents SET status='running', worker=?, action=?, lane=? WHERE id=?",
                (worker, action, lane, queue("beta")),
            )
        conn.commit()

    def apply(row: int, name: str) -> bool:
        if name == "claim":
            return intents.claim(conn, row, worker="w", max_gates=1, now=1.0)
        if name == "reap":
            return intents.reap(conn, row, result={}, now=2.0)
        if name == "requeue":
            return intents.requeue(conn, row, now=2.0)
        if name == "other_intent_in_lane":
            # not a push, so that it fills the lane and no gate
            toggle("lane", "spawn", "push:alpha")
        elif name == "other_push_gates":
            toggle("gate", "push", "push:beta")
        else:
            return store.finish_intent(conn, row, status=name.removeprefix("end_"), result={})
        return True

    def project(row: int) -> intents.IntentState:
        return intents.ClaimStore(conn, row, worker="w", max_gates=1, now=0.0).load()

    assert_conforms(
        intents.MODEL,
        fresh=fresh,
        apply=apply,
        project=project,
        environment=frozenset({"other_intent_in_lane", "other_push_gates"}),
    )


def test_the_peer_record_code_conforms_to_its_model(home):
    now = 1_000_000.0
    peer = pair.PairedPeer(
        node="n1",
        host="10.0.0.1",
        port=1,
        cert_pem="-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n",
        paired_at=now,
    )

    def fresh() -> str:
        for name in ("peers.json", "removed.json"):
            (pair.lan_dir() / name).unlink(missing_ok=True)
        return peer.node

    def apply(node: str, name: str) -> bool:
        match name:
            case "save" | "save_pending":
                since = now if name == "save_pending" else 0.0
                pair.save_peer(dataclasses.replace(peer, pending_since=since))
                return True
            case "confirm":
                return pair.confirm_peer(node)
            case "update":
                return pair.update_peer(node, host="10.0.0.2") is not None
            case "remove":
                return pair.remove_peer(node) is not None
            case "expire":
                return pair.expire_pending(now) == [node]
            case "age":
                old = pair.load_peers()[node]
                aged = dataclasses.replace(old, pending_since=now - pair.PENDING_TTL)
                pair._write_peers({node: aged})
                return True
        raise AssertionError(f"no code for the action {name}")

    def project(node: str) -> str:
        return pair._status(pair.load_peers().get(node), now)

    assert_conforms(
        pair.PEER_MODEL,
        fresh=fresh,
        apply=apply,
        project=project,
        environment=frozenset({"age"}),
    )


def test_the_claim_code_conforms_to_its_model(conn):
    def fresh() -> sqlite3.Connection:
        conn.execute("DELETE FROM claims")
        conn.commit()
        return conn

    def take(db: sqlite3.Connection, session: str) -> bool:
        return store.acquire_claim(
            db,
            resource="push:repo",
            holder_session=session,
            holder_handle=None,
            project=None,
            ttl_seconds=60,
            note=None,
        )["ok"]

    def apply(db: sqlite3.Connection, name: str) -> bool:
        match name:
            case "acquire":
                return take(db, "me")
            case "release":
                return store.release_claim(db, resource="push:repo", holder_session="me")
            case "holder_ends":
                held = db.execute("SELECT 1 FROM claims WHERE holder_session='me'").fetchone()
                store.end_session(db, "me")
                return held is not None
            case "other_acquires":
                return take(db, "other")
            case "other_ends":
                return store.release_claim(db, resource="push:repo", holder_session="other")
        raise AssertionError(f"no code for the action {name}")

    assert_conforms(
        claims.MODEL,
        fresh=fresh,
        apply=apply,
        project=lambda db: claims.ClaimRow(db, "push:repo", "me", now=time.time()).load(),
        environment=frozenset({"other_acquires", "other_ends"}),
    )


def test_the_room_scope_code_conforms_to_its_model(conn):
    def fresh() -> sqlite3.Connection:
        conn.execute("DELETE FROM topics")
        conn.execute("DELETE FROM messages")
        conn.commit()
        return conn

    def apply(db: sqlite3.Connection, name: str) -> bool:
        room = rooms.RoomRow(db, "design", now=0.0)
        before = room.load()
        match name:
            case "create_local" | "create_shared":
                if before.scope != rooms.NONE:
                    return False
                store.ensure_topic(
                    db, "design", scope="shared" if name == "create_shared" else "local"
                )
            case "share" | "unshare":
                if before.scope == rooms.NONE:  # set_topic_scope creates the room first
                    return False
                store.set_topic_scope(db, "design", "shared" if name == "share" else "local")
            case "peer_post":
                return lan._accept_room(db, "design")
            case "local_post":
                if before.scope == rooms.NONE or before.own_posts:
                    return False
                store.post_message(
                    db, from_session="s1", from_handle=None, body="hi", topic="design"
                )
        db.commit()
        return True

    assert_conforms(
        rooms.MODEL,
        fresh=fresh,
        apply=apply,
        project=lambda db: rooms.RoomRow(db, "design", now=0.0).load(),
    )


def test_the_pin_window_code_conforms_to_its_model():
    def fresh() -> tuple[pair.Pairing, pair.Window]:
        pairing = pair.Pairing()
        return pairing, pairing.open()

    def apply(real: tuple[pair.Pairing, pair.Window], name: str) -> bool:
        pairing, w = real
        before = pair.WindowStore(pairing, w, at=0.0).load()
        match name:
            case "wrong_pin" | "last_wrong_pin":
                # One code path: ``fail`` picks the action from the count.
                last = before.fails == pair.MAX_TRIES - 1
                if before.status != "open" or last != (name == "last_wrong_pin"):
                    return False
                pairing.fail(w)
                return True
            case "consume":
                return pairing.consume(w, "n1") is None
            case "expire":
                pairing.live(now=w.expires_at)
            case "replace":
                pairing.open()
        return pair.WindowStore(pairing, w, at=0.0).load() != before

    assert_conforms(
        pair.WINDOW_MODEL,
        fresh=fresh,
        apply=apply,
        project=lambda real: pair.WindowStore(real[0], real[1], at=0.0).load(),
    )


def test_the_wan_cursor_code_conforms_to_its_model(conn, monkeypatch):
    peer = wan.Peer("10.0.0.2", 1)
    key = wan.status_key("alpha", peer)
    remote = {"node": "n1", "count": 1}

    def pull(host, port, project, since, token, node):
        # The answer of ``lan.pull_from_peer``: rows, the highest id it covers, the peer's node.
        return [], max(since, remote["count"]), remote["node"]

    monkeypatch.setattr(lan, "pull_from_peer", pull)

    def fresh() -> dict[str, object]:
        remote.update(node="n1", count=1)
        (store.home() / "wan_sync.json").write_text(
            json.dumps({"peers": {key: {"cursor": 1, "node": "n1"}}})
        )
        return remote

    def apply(real: dict[str, object], name: str) -> bool:
        match name:
            case "produce":
                real["count"] = int(str(real["count"])) + 1
            case "reset":
                real.update(node="n2", count=1)
            case "sync":
                wan.sync_round([peer], "alpha", None, conn=conn, node="me")
        return True

    def project(real: dict[str, object]) -> wan.Sync:
        entry = json.loads((store.home() / "wan_sync.json").read_text())["peers"][key]
        return wan.Sync(str(real["node"]), int(str(real["count"])), entry["cursor"], entry["node"])

    assert_conforms(
        wan.CURSOR_MODEL,
        fresh=fresh,
        apply=apply,
        project=project,
        environment=frozenset({"produce", "reset"}),
    )


# ``replay_store`` drives the store class alone, through ``Machine``, and also tries a stale write
# after each change. It fits a store that writes every action of its model. The tests above call
# the functions the application calls.
def test_the_grant_store_refuses_what_the_model_refuses_and_stale_writes(conn):
    key = grants.GrantKey.of("alpha", "project", "beta", "send")

    def make_store() -> grants.GrantStore:
        conn.execute("DELETE FROM grants")
        conn.commit()
        return grants.GrantStore(conn, key)

    result = replay_store(grants.MODEL, make_store)
    assert result.ok, str(result)


def test_the_pin_window_store_refuses_what_the_model_refuses_and_stale_writes():
    def make_store() -> pair.WindowStore:
        pairing = pair.Pairing()
        return pair.WindowStore(pairing, pairing.open(), at=0.0)

    result = replay_store(pair.WINDOW_MODEL, make_store)
    assert result.ok, str(result)
