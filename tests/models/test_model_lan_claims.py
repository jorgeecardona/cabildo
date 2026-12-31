"""Claims shown across laptops: they inform, and two laptops can hold one claim (CONNECT-6, D-5).

One resource, one claim per laptop, and what each laptop last pulled from each other one. A laptop
takes a claim with no regard for what it pulled: D-5. The tests pin the consequence, two holders.

``claims_model`` is checked with ``musil``. Its moves are then replayed on real buses with
``store.acquire_claim``, ``store.export_claims`` and ``store.replace_remote_claims``.
"""

from __future__ import annotations

import itertools
import shutil
from dataclasses import dataclass, replace

from musil import Action, Model, check
from musil.conformance import generate_traces, replay

from cabildo import store


@dataclass(frozen=True, slots=True)
class Claims:
    mine: tuple[bool, ...]  # per laptop, it holds the claim
    seen: tuple[bool, ...]  # per (viewer, holder) pair, the viewer shows the holder's claim
    warned: tuple[bool, ...]  # per laptop, the claim it holds was taken with a warning


def _pairs(n: int) -> tuple[tuple[int, int], ...]:
    """``(viewer, holder)``: ``viewer`` pulls from ``holder``."""
    return tuple(itertools.permutations(range(n), 2))


def _set(t: tuple[bool, ...], i: int, value: bool) -> tuple[bool, ...]:
    return (*t[:i], value, *t[i + 1 :])


def _start(n: int) -> Claims:
    return Claims((False,) * n, (False,) * len(_pairs(n)), (False,) * n)


def _shown(s: Claims, viewer: int) -> bool:
    return any(s.seen[i] for i, (v, _) in enumerate(_pairs(len(s.mine))) if v == viewer)


def claims_model(n: int, *, blocking: bool = False) -> Model[Claims]:
    """``n`` laptops. ``blocking`` refuses a claim that is shown from another laptop."""
    actions: list[Action[Claims]] = []
    for i in range(n):
        actions.append(
            Action(
                f"acquire_{i}",
                lambda s, i=i: not s.mine[i] and not (blocking and _shown(s, i)),
                lambda s, i=i: replace(
                    s, mine=_set(s.mine, i, True), warned=_set(s.warned, i, _shown(s, i))
                ),
            )
        )
        actions.append(
            Action(
                f"release_{i}",
                lambda s, i=i: s.mine[i],
                lambda s, i=i: replace(
                    s, mine=_set(s.mine, i, False), warned=_set(s.warned, i, False)
                ),
            )
        )
    for k, (viewer, holder) in enumerate(_pairs(n)):
        # A link that is down is this pull not being taken.
        actions.append(
            Action(
                f"pull_{viewer}_{holder}",
                lambda s, k=k, h=holder: s.seen[k] != s.mine[h],
                lambda s, k=k, h=holder: replace(s, seen=_set(s.seen, k, s.mine[h])),
            )
        )
        # The holder released and cannot be reached: the shown row runs out by its own time.
        actions.append(
            Action(
                f"lapse_{viewer}_{holder}",
                lambda s, k=k, h=holder: s.seen[k] and not s.mine[h],
                lambda s, k=k: replace(s, seen=_set(s.seen, k, False)),
            )
        )
    return Model(init=_start(n), actions=actions)


def _one_holder(model: Model[Claims]) -> Model[Claims]:
    return replace(model, invariants={"one holder": lambda s: sum(s.mine) <= 1})


def test_two_laptops_can_hold_one_claim():
    result = check(_one_holder(claims_model(3)))
    assert not result.ok
    assert [step.action for step in result.trace[1:]] == ["acquire_0", "acquire_1"]


def test_two_holders_happen_even_if_a_shown_claim_refused():
    # Between the claim and the next pull, the other laptop shows nothing.
    assert not check(_one_holder(claims_model(2, blocking=True))).ok


def test_a_claim_is_free_to_take_whatever_the_other_laptops_hold():
    base = claims_model(3)
    model = replace(
        base,
        invariants={
            "a free laptop can always claim": lambda s: all(
                held or any(a.name == f"acquire_{i}" and a.enabled(s) for a in base.actions)
                for i, held in enumerate(s.mine)
            )
        },
    )
    result = check(model)
    assert result.ok, f"{result.invariant}: {[step.action for step in result.trace]}"


# -- replay on the real code ------------------------------------------------ #

LAPTOPS = 2
RESOURCE = "push:oss"
PROJECT = "/home/x/oss"


class Buses:
    """One real bus per laptop."""

    def __init__(self, path, monkeypatch) -> None:
        # one folder per laptop for every trace: a folder per trace is hundreds of MB
        self.conns = []
        for n in range(LAPTOPS):
            shutil.rmtree(path / f"{n}", ignore_errors=True)
            monkeypatch.setenv("CABILDO_HOME", str(path / f"{n}"))
            self.conns.append(store.connect())
        self.warned = [False] * LAPTOPS

    def apply(self, name: str) -> None:
        verb, *who = name.split("_")
        i = int(who[0])
        conn = self.conns[i]
        if verb == "acquire":
            got = store.acquire_claim(
                conn,
                resource=RESOURCE,
                holder_session=f"s{i}",
                holder_handle=None,
                project=PROJECT,
                ttl_seconds=600,
                note=None,
            )
            assert got["ok"]
            self.warned[i] = "warning" in got
        elif verb == "release":
            assert store.release_claim(conn, resource=RESOURCE, holder_session=f"s{i}")
            self.warned[i] = False
        elif verb == "pull":
            h = int(who[1])
            rows = store.export_claims(self.conns[h], frozenset({"oss"}))
            store.replace_remote_claims(conn, f"node{h}", f"laptop{h}", rows)
        else:  # lapse: the time of the row passes
            conn.execute("UPDATE remote_claims SET expires_at=0 WHERE node=?", (f"node{who[1]}",))
            conn.commit()

    def project(self) -> Claims:
        mine = tuple(bool(store.list_claims(conn)) for conn in self.conns)
        seen = tuple(
            any(c["laptop"] == f"laptop{h}" for c in store.list_remote_claims(self.conns[v]))
            for v, h in _pairs(LAPTOPS)
        )
        return Claims(mine, seen, tuple(self.warned))


def test_the_real_claims_make_the_same_moves_as_the_model(tmp_path, monkeypatch):
    start = _start(LAPTOPS)

    def step(real: Buses | None, name: str) -> Buses | None:
        real = real or Buses(tmp_path, monkeypatch)
        real.apply(name)
        return real

    # start=None: replay compares it with the initial state before the first move
    result = replay(
        generate_traces(claims_model(LAPTOPS), cover="edges"),
        step_fn=step,
        project=lambda real: start if real is None else real.project(),
        start=None,
    )
    assert result.ok, str(result)
