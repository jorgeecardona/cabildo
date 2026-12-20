"""Model-driven check of how cabildo connects laptops (decision D-3, CONNECT-1 to CONNECT-4).

Five properties, each with two models. The model of today's code breaks the property and
musil prints the steps. The model of the fixed design passes.

  1. Interrupted pairing. ``pair.answer_pair`` saves B, then sends the final "ok". ``pair.join``
     saves A after it reads that "ok". When the "ok" is lost, A has B and B does not have A.
     Fixed: A saves B as pending, B confirms with its first pull, and a pending record that is
     never confirmed expires. A pull answered "not paired" makes B remove A.
  2. Two joiners, one PIN. ``pairing.live()`` and ``pairing.close(w)`` are a network round trip
     apart, so two laptops with the same PIN both pass ``live()`` and both are saved. A laptop
     that comes later reads "no pairing window open". Fixed: one locked step claims the window,
     and the loser reads "already used".
  3. Lost update of ``peers.json``. ``pair.save_peer`` is load, change, write with no lock. Two
     writers that load the same file lose one peer. Fixed: one lock around load and write.
  4. Room scope. A room that is ``shared`` on B is ``local`` on A, and ``join_topic`` sets the
     scope only when it creates the room, so A's reply never reaches B. Fixed: a post of a
     shared room sets the room to ``shared`` on the laptop that receives it, and ``join_topic``
     may change the scope of a room that exists.
  5. Revoke during a pull. There is no revoke command today. A revoke written like
     ``save_peer`` (load, remove, write) loses against a concurrent ``save_peer``: the revoked
     laptop is written back and its next pull is answered. Fixed: the same lock as in 3.

The models check the design, not ``pair.py``: sockets, TLS, mDNS and the PIN proof are not in
them. The lock of 3 and 5 must hold across processes (the daemon and a command run over SSH
write the same file); a model cannot tell a thread lock from a file lock.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

import pytest

pytest.importorskip("musil")  # dev-only, needs Python >=3.12
from musil import Action, Model, assert_ok, assert_violates, check, check_liveness, explore


def _never_stuck(state: object) -> bool:
    """Every state may be the last one: these protocols end, and deadlock is not the question."""
    del state
    return True


# --------------------------------------------------------------------------- #
# 1. Interrupted pairing
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Handshake:
    """The end of one pairing between A (answers) and B (joins), after a right PIN.

    ``a_peer`` is A's record of B: ``none``, ``pending`` (fixed design only) or ``saved``.
    ``b_peer`` is B's record of A: ``none``, ``unverified`` (fixed design only) or ``saved``.
    ``ok`` is the final message from A: ``unsent``, ``flying``, ``lost`` or ``read``.
    ``pull`` is B's confirming pull: ``idle``, ``flying``, or A's answer ``yes`` / ``no``.
    """

    a_peer: str = "none"
    b_peer: str = "none"
    ok: str = "unsent"
    pull: str = "idle"


def _at_rest(s: Handshake) -> bool:
    """The pairing is over: nothing in flight, no record waiting for a confirmation."""
    return (
        s.ok in ("lost", "read")
        and s.pull == "idle"
        and s.a_peer != "pending"
        and s.b_peer != "unverified"
    )


PAIRED_BOTH_OR_NEITHER = {
    "at-rest-a-has-b-iff-b-has-a": lambda s: (
        not _at_rest(s) or (s.a_peer == "saved") == (s.b_peer == "saved")
    ),
}

_DROP_OK = Action("ok_is_lost", lambda s: s.ok == "flying", lambda s: replace(s, ok="lost"))


def _handshake_today() -> Model[Handshake]:
    """``answer_pair`` saves B and then sends "ok"; ``join`` saves A when it reads it."""
    return Model(
        init=Handshake(),
        actions=[
            Action(
                "a_saves_b",
                lambda s: s.a_peer == "none" and s.ok == "unsent",
                lambda s: replace(s, a_peer="saved"),
            ),
            Action(
                "a_sends_ok",
                lambda s: s.a_peer == "saved" and s.ok == "unsent",
                lambda s: replace(s, ok="flying"),
            ),
            _DROP_OK,
            Action(
                "b_reads_ok_and_saves_a",
                lambda s: s.ok == "flying",
                lambda s: replace(s, ok="read", b_peer="saved"),
            ),
        ],
        invariants=PAIRED_BOTH_OR_NEITHER,
        terminal=_never_stuck,
    )


def _a_answers_pull(s: Handshake) -> Handshake:
    """A answers B's pull: a pending or saved B is confirmed, an unknown B is refused."""
    if s.a_peer in ("pending", "saved"):
        return replace(s, a_peer="saved", pull="yes")
    return replace(s, pull="no")


def _b_reads_answer(s: Handshake) -> Handshake:
    """B keeps A after a "yes" and removes A after "not paired"."""
    return replace(s, b_peer="saved" if s.pull == "yes" else "none", pull="idle")


def _handshake_fixed() -> Model[Handshake]:
    """A's record is pending until B's first pull; B's record is unverified until the answer."""
    return Model(
        init=Handshake(),
        actions=[
            Action(
                "a_saves_b_pending",
                lambda s: s.a_peer == "none" and s.ok == "unsent",
                lambda s: replace(s, a_peer="pending"),
            ),
            Action(
                "a_sends_ok",
                lambda s: s.a_peer == "pending" and s.ok == "unsent",
                lambda s: replace(s, ok="flying"),
            ),
            _DROP_OK,
            Action(
                "b_reads_ok_and_saves_a_unverified",
                lambda s: s.ok == "flying",
                lambda s: replace(s, ok="read", b_peer="unverified"),
            ),
            Action(
                "b_pulls",
                lambda s: s.b_peer == "unverified" and s.pull == "idle",
                lambda s: replace(s, pull="flying"),
            ),
            Action("a_answers_pull", lambda s: s.pull == "flying", _a_answers_pull),
            Action("b_reads_answer", lambda s: s.pull in ("yes", "no"), _b_reads_answer),
            # B's pull or A's answer is lost: B times out and pulls again.
            Action(
                "pull_is_lost",
                lambda s: s.pull != "idle",
                lambda s: replace(s, pull="idle"),
            ),
            Action(
                "a_pending_expires",
                lambda s: s.a_peer == "pending",
                lambda s: replace(s, a_peer="none"),
            ),
        ],
        invariants=PAIRED_BOTH_OR_NEITHER,
        terminal=_never_stuck,
    )


def test_pairing_today_a_lost_ok_leaves_a_with_b_and_b_without_a():
    result = check(_handshake_today())
    assert_violates(
        result,
        kind="invariant",
        invariant="at-rest-a-has-b-iff-b-has-a",
        via=["a_saves_b", "a_sends_ok", "ok_is_lost"],
        where=lambda s: s.a_peer == "saved" and s.b_peer == "none",
    )
    assert result.action_names == ("a_saves_b", "a_sends_ok", "ok_is_lost")


def test_pairing_fixed_both_or_neither_at_rest():
    model = _handshake_fixed()
    assert_ok(check(model))
    # The check means something only when both ends of the property are reached at rest.
    rest = [s for s in explore(model).states if _at_rest(s)]
    assert any(s.a_peer == "saved" and s.b_peer == "saved" for s in rest)
    assert any(s.a_peer == "none" and s.b_peer == "none" for s in rest)


# --------------------------------------------------------------------------- #
# 2. Two joiners, one PIN
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Window:
    """One pairing window on A and two laptops, ``b`` and ``c``, that both hold its PIN.

    ``used_by`` is the laptop that was saved first. Today's code does not keep it; the model
    does, so the invariant can say what the loser should have read. Each joiner is ``idle``,
    ``seen`` (A's thread passed ``pairing.live()``), ``saved``, or was refused with
    ``no_window`` or ``already_used``.
    """

    open: bool = True
    used_by: str | None = None
    b: str = "idle"
    c: str = "idle"


JOINERS = ("b", "c")

ONE_PEER_PER_WINDOW = {
    "one-peer-per-window": lambda s: not (s.b == "saved" and s.c == "saved"),
}
LOSER_IS_TOLD_WHY = {
    "loser-reads-already-used": lambda s: not (s.used_by is not None and "no_window" in (s.b, s.c)),
}


def _live_today(s: Window, j: str) -> Window:
    """``pairing.live()``: a closed window is "no pairing window open", whoever closed it."""
    return replace(s, **{j: "seen" if s.open else "no_window"})


def _save_today(s: Window, j: str) -> Window:
    """``save_peer`` and ``pairing.close(w)``, with no second look at the window."""
    return replace(s, open=False, used_by=s.used_by or j, **{j: "saved"})


def _live_fixed(s: Window, j: str) -> Window:
    """A window closed by a right PIN answers "already used" and names the laptop."""
    if s.open:
        return replace(s, **{j: "seen"})
    return replace(s, **{j: "already_used" if s.used_by else "no_window"})


def _claim_fixed(s: Window, j: str) -> Window:
    """One locked step: the first right PIN takes the window, the second is refused."""
    if s.open:
        return replace(s, open=False, used_by=j, **{j: "saved"})
    return replace(s, **{j: "already_used"})


def _window_model(live, save, save_name: str, invariants) -> Model[Window]:
    """Both joiners run the same two steps on A, in any order."""
    actions: list[Action[Window]] = []
    for j in JOINERS:
        actions += [
            Action(f"live_{j}", lambda s, j=j: getattr(s, j) == "idle", lambda s, j=j: live(s, j)),
            Action(
                f"{save_name}_{j}",
                lambda s, j=j: getattr(s, j) == "seen",
                lambda s, j=j: save(s, j),
            ),
        ]
    return Model(init=Window(), actions=actions, invariants=invariants, terminal=_never_stuck)


def test_pin_today_two_joiners_are_both_saved():
    result = check(_window_model(_live_today, _save_today, "save", ONE_PEER_PER_WINDOW))
    assert_violates(
        result,
        kind="invariant",
        invariant="one-peer-per-window",
        via=["live_b", "live_c", "save_b", "save_c"],
    )
    # Both threads pass live() before either one closes the window.
    names = result.action_names
    assert max(names.index("live_b"), names.index("live_c")) < min(
        names.index("save_b"), names.index("save_c")
    )


def test_pin_today_the_second_joiner_reads_no_window_open():
    result = check(_window_model(_live_today, _save_today, "save", LOSER_IS_TOLD_WHY))
    assert_violates(result, kind="invariant", invariant="loser-reads-already-used")
    assert len(result.action_names) == 3  # live, save, then the other laptop's live


def test_pin_fixed_one_peer_saved_and_the_loser_reads_already_used():
    model = _window_model(
        _live_fixed, _claim_fixed, "claim", ONE_PEER_PER_WINDOW | LOSER_IS_TOLD_WHY
    )
    assert_ok(check(model))
    ends = [s for s in explore(model).states if "idle" not in (s.b, s.c) and not s.open]
    assert ends
    assert all(
        sorted((s.b, s.c)) == ["already_used", "saved"] for s in ends if "seen" not in (s.b, s.c)
    )


# --------------------------------------------------------------------------- #
# 3. Lost update of peers.json, and 5. revoke during a pull
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Writer:
    """One writer of ``peers.json``: it adds or removes ``node``.

    ``phase`` is ``idle``, ``loaded`` (it holds ``snapshot``, the file as it read it) or ``done``.
    """

    op: str  # add | remove
    node: str
    phase: str = "idle"
    snapshot: tuple[str, ...] = ()


@dataclass(frozen=True)
class Peers:
    """``peers.json`` as a sorted tuple of node names, two writers, and one pull from B.

    ``lock`` is the writer that holds the file lock (fixed design only). ``pull`` is ``none``,
    ``serving`` (A read the file and found B), ``refused`` or ``answered``. ``pull_after_revoke``
    is whether that pull started after the revoke returned.
    """

    file: tuple[str, ...]
    first: Writer
    second: Writer
    lock: str | None = None
    pull: str = "none"
    pull_after_revoke: bool = False


WRITERS = ("first", "second")


def _changed(snapshot: tuple[str, ...], w: Writer) -> tuple[str, ...]:
    """The file content ``w`` writes: its own snapshot with its one change."""
    nodes = set(snapshot) | {w.node} if w.op == "add" else set(snapshot) - {w.node}
    return tuple(sorted(nodes))


def _load(s: Peers, name: str, *, lock: bool) -> Peers:
    w: Writer = getattr(s, name)
    loaded = replace(w, phase="loaded", snapshot=s.file)
    return replace(s, lock=name if lock else s.lock, **{name: loaded})


def _write(s: Peers, name: str, *, unlock: bool) -> Peers:
    w: Writer = getattr(s, name)
    done = replace(w, phase="done")
    return replace(s, file=_changed(w.snapshot, w), lock=None if unlock else s.lock, **{name: done})


def _writer_actions(name: str, *, locked: bool) -> list[Action[Peers]]:
    """Load and write as two steps. With ``locked`` the pair runs under the file lock."""
    return [
        Action(
            f"{name}_loads",
            lambda s: getattr(s, name).phase == "idle" and (not locked or s.lock is None),
            lambda s: _load(s, name, lock=locked),
        ),
        Action(
            f"{name}_writes",
            lambda s: getattr(s, name).phase == "loaded",
            lambda s: _write(s, name, unlock=locked),
        ),
    ]


def _all_done(s: Peers) -> bool:
    return s.first.phase == "done" and s.second.phase == "done"


def _two_saves(*, locked: bool) -> Model[Peers]:
    """An ``answer_pair`` thread saves B while a ``pair`` action saves C."""
    return Model(
        init=Peers(file=(), first=Writer("add", "B"), second=Writer("add", "C")),
        actions=[a for name in WRITERS for a in _writer_actions(name, locked=locked)],
        invariants={"both-peers-in-the-file": lambda s: not _all_done(s) or s.file == ("B", "C")},
        terminal=_never_stuck,
    )


def test_peers_file_today_two_saves_lose_one_peer():
    result = check(_two_saves(locked=False))
    assert_violates(
        result,
        kind="invariant",
        invariant="both-peers-in-the-file",
        via=["first_loads", "second_loads", "first_writes", "second_writes"],
        where=lambda s: len(s.file) == 1,
    )


def test_peers_file_fixed_a_lock_keeps_both_peers():
    assert_ok(check(_two_saves(locked=True)))


def _pull_starts(s: Peers) -> Peers:
    """``lan.Service._one`` reads the file once, when B's connection arrives."""
    known = "B" in s.file
    return replace(
        s, pull="serving" if known else "refused", pull_after_revoke=s.first.phase == "done"
    )


def _revoke_and_save(*, locked: bool) -> Model[Peers]:
    """``first`` revokes B, ``second`` saves C (an ``answer_pair`` thread), and B pulls once."""
    pull = [
        Action("b_pull_starts", lambda s: s.pull == "none", _pull_starts),
        Action(
            "a_answers_b_pull", lambda s: s.pull == "serving", lambda s: replace(s, pull="answered")
        ),
    ]
    return Model(
        init=Peers(file=("B",), first=Writer("remove", "B"), second=Writer("add", "C")),
        actions=[a for name in WRITERS for a in _writer_actions(name, locked=locked)] + pull,
        invariants={
            "no-pull-answered-after-revoke": lambda s: (
                not (s.pull == "answered" and s.pull_after_revoke)
            ),
        },
        terminal=_never_stuck,
    )


def test_revoke_today_a_concurrent_save_writes_the_revoked_laptop_back():
    result = check(_revoke_and_save(locked=False))
    assert_violates(
        result,
        kind="invariant",
        invariant="no-pull-answered-after-revoke",
        via=["second_loads", "first_writes", "second_writes", "b_pull_starts", "a_answers_b_pull"],
        where=lambda s: "B" in s.file,
    )
    names = result.action_names
    # The save read the file before the revoke wrote it, and wrote its stale copy after.
    assert names.index("second_loads") < names.index("first_writes") < names.index("second_writes")


def test_revoke_fixed_no_pull_that_starts_after_it_is_answered():
    model = _revoke_and_save(locked=True)
    assert_ok(check(model))
    states = explore(model).states
    # A pull that started before the revoke may still be answered; one after it is refused.
    assert any(s.pull == "answered" and not s.pull_after_revoke for s in states)
    assert any(s.pull == "refused" and s.pull_after_revoke for s in states)


# --------------------------------------------------------------------------- #
# 4. Room scope
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Room:
    """One room that is ``shared`` on B, seen from A.

    ``a_scope`` is the scope of A's row for the room; ``None`` means no row, which
    ``store.implied_scope`` reads as ``local``. ``b_cursor_passed`` is B's pull cursor moving
    past A's reply: ``lan.select_all`` moves it over a row it does not send.
    """

    a_scope: str | None = None
    posted_b: bool = False
    a_has_post: bool = False
    asked_shared: bool = False
    a_replied: bool = False
    b_cursor_passed: bool = False
    b_has_reply: bool = False


def _room_model(*, fixed: bool, invariants=None) -> Model[Room]:
    """Post on B, merge on A, ``join_topic`` on A, reply on A, pull on B."""

    def merge(s: Room) -> Room:
        # Fixed: a post of a shared room sets the room to shared where it arrives.
        return replace(s, a_has_post=True, a_scope="shared" if fixed else s.a_scope)

    def join_shared(s: Room) -> Room:
        # Today ensure_topic leaves an existing row as it is.
        scope = "shared" if fixed or s.a_scope is None else s.a_scope
        return replace(s, asked_shared=True, a_scope=scope)

    def pull_b(s: Room) -> Room:
        return replace(s, b_cursor_passed=True, b_has_reply=s.a_scope == "shared")

    return Model(
        init=Room(),
        actions=[
            Action("post_on_b", lambda s: not s.posted_b, lambda s: replace(s, posted_b=True)),
            Action("merge_on_a", lambda s: s.posted_b and not s.a_has_post, merge, fair="weak"),
            # join_topic with its default scope creates a local row when there is none.
            Action("join_on_a", lambda s: s.a_scope is None, lambda s: replace(s, a_scope="local")),
            Action("join_shared_on_a", lambda s: not s.asked_shared, join_shared),
            # send() also creates the row, local, when there is none.
            Action(
                "reply_on_a",
                lambda s: s.a_has_post and not s.a_replied,
                lambda s: replace(s, a_replied=True, a_scope=s.a_scope or "local"),
            ),
            Action(
                "pull_on_b", lambda s: s.a_replied and not s.b_cursor_passed, pull_b, fair="weak"
            ),
        ],
        invariants=invariants or {},
        terminal=_never_stuck,
    )


SCOPES_EQUAL = {
    "scope-on-a-equals-scope-on-b": lambda s: not s.a_has_post or s.a_scope == "shared",
}
JOIN_SHARED_TAKES_EFFECT = {
    "join-shared-sets-the-scope": lambda s: not s.asked_shared or s.a_scope == "shared",
}


def _reply_reaches_b(model: Model[Room]):
    """Whenever A has replied, B gets the reply, with merge and pull run fairly."""
    return check_liveness(
        model,
        goal=lambda s: s.b_has_reply,
        leadsto_from=lambda s: s.a_replied,
        goal_name="reply-reaches-b",
    )


def test_room_today_the_room_is_local_on_a_after_the_merge():
    result = check(_room_model(fixed=False, invariants=SCOPES_EQUAL))
    assert_violates(result, kind="invariant", via=["post_on_b", "merge_on_a"])


def test_room_today_join_shared_does_not_change_a_room_that_exists():
    result = check(_room_model(fixed=False, invariants=JOIN_SHARED_TAKES_EFFECT))
    assert_violates(result, kind="invariant", via=["join_on_a", "join_shared_on_a"])
    assert result.witness is not None
    assert result.witness.a_scope == "local"


def test_room_today_the_reply_from_a_never_reaches_b():
    result = _reply_reaches_b(_room_model(fixed=False))
    # musil starts the trace at the state where A has replied: the room is local there,
    # and no later step sends the reply.
    assert_violates(
        result, kind="p-unreachable", where=lambda s: s.a_replied and s.a_scope == "local"
    )


def test_room_fixed_scopes_are_equal_and_the_reply_reaches_b():
    model = _room_model(fixed=True, invariants=SCOPES_EQUAL | JOIN_SHARED_TAKES_EFFECT)
    assert_ok(check(model))
    assert_ok(_reply_reaches_b(model))
    assert any(s.b_has_reply for s in explore(model).states)
