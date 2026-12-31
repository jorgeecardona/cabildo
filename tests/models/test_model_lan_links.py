"""Message sync across 3 laptops with links that are down in one direction (CONNECT-6, D-5).

A pull is ``lan.select_all`` on the sender and ``lan.merge_incoming`` on the receiver. A link is
one direction: ``(src, dst)`` down means ``dst`` cannot pull from ``src``, while ``src`` may still
pull from ``dst``.

The model starts from every set of down links. Each link comes back up once and stays up. One pull
cursor may be lost once, which re-sends rows the receiver already has.

``sync_model`` is checked with ``musil``. Its moves are then replayed on 3 real buses. The replay
does not run ``Service.sync_once``: the test keeps the cursors itself.
"""

from __future__ import annotations

import itertools
import shutil
from dataclasses import dataclass, replace

from musil import Action, Model, check, check_liveness
from musil.conformance import generate_traces, replay

from cabildo import lan, store

NODES = (0, 1, 2)
LINKS = tuple(itertools.permutations(NODES, 2))
"""``(src, dst)``: ``dst`` pulls from ``src``."""

# (origin laptop, project) of each message. A message is named by its index here.
MESSAGES = ((0, "work"), (0, "oss"), (1, "oss"), (2, "oss"))

# What each laptop sends to each other one. Laptop 0 shares "work" with laptop 1 only, and
# laptop 1 shares "work" with laptop 2: a relay through laptop 1 would carry it too far.
SHARE: dict[tuple[int, int], frozenset[str]] = {
    (0, 1): frozenset({"oss", "work"}),
    (0, 2): frozenset({"oss"}),
    (1, 0): frozenset({"oss", "work"}),
    (1, 2): frozenset({"oss", "work"}),
    (2, 0): frozenset({"oss"}),
    (2, 1): frozenset({"oss"}),
}


@dataclass(frozen=True, slots=True)
class Net:
    logs: tuple[tuple[int, ...], ...]  # per laptop, the messages it holds, in arrival order
    cursors: tuple[int, ...]  # per link, how many rows of the sender's bus were scanned
    down: frozenset[tuple[int, int]]
    losses: int  # how many cursors may still be lost


def _start(down: frozenset[tuple[int, int]], losses: int = 1) -> Net:
    logs = tuple(tuple(m for m, (origin, _) in enumerate(MESSAGES) if origin == n) for n in NODES)
    return Net(logs, (0,) * len(LINKS), down, losses)


ALL_UP: frozenset[tuple[int, int]] = frozenset()


def _pull(s: Net, link: int, *, relay: bool, dedup: bool) -> Net:
    src, dst = LINKS[link]
    log = list(s.logs[dst])
    for m in s.logs[src][s.cursors[link] :]:
        origin, project = MESSAGES[m]
        if (origin != src and not relay) or project not in SHARE[src, dst]:
            continue
        if m in log and dedup:
            continue
        log.append(m)
    logs = tuple(tuple(log) if n == dst else s.logs[n] for n in NODES)
    cursors = tuple(len(s.logs[src]) if i == link else c for i, c in enumerate(s.cursors))
    return replace(s, logs=logs, cursors=cursors)


def _pull_enabled(s: Net, link: int) -> bool:
    src, dst = LINKS[link]
    return (src, dst) not in s.down and s.cursors[link] < len(s.logs[src])


def _no_duplicate(s: Net) -> bool:
    return all(len(set(log)) == len(log) for log in s.logs)


def _only_shared(s: Net) -> bool:
    return all(
        MESSAGES[m][0] == n or MESSAGES[m][1] in SHARE[MESSAGES[m][0], n]
        for n in NODES
        for m in s.logs[n]
    )


def _delivered(s: Net) -> bool:
    return all(
        m in s.logs[n]
        for m, (origin, project) in enumerate(MESSAGES)
        for n in NODES
        if n != origin and project in SHARE[origin, n]
    )


def sync_model(
    init: list[Net],
    *,
    relay: bool = False,
    dedup: bool = True,
    broken: frozenset[tuple[int, int]] = frozenset(),
) -> Model[Net]:
    """The sync of 3 laptops. ``broken`` links never come back up."""
    actions: list[Action[Net]] = []
    for i, (src, dst) in enumerate(LINKS):
        actions.append(
            Action(
                f"pull_{src}_{dst}",
                lambda s, i=i: _pull_enabled(s, i),
                lambda s, i=i: _pull(s, i, relay=relay, dedup=dedup),
                fair="weak",
            )
        )
        actions.append(
            Action(
                f"lose_cursor_{src}_{dst}",
                lambda s, i=i: s.losses > 0 and s.cursors[i] > 0,
                lambda s, i=i: replace(
                    s,
                    cursors=tuple(0 if j == i else c for j, c in enumerate(s.cursors)),
                    losses=s.losses - 1,
                ),
            )
        )
        if (src, dst) not in broken:
            actions.append(
                Action(
                    f"heal_{src}_{dst}",
                    lambda s, link=(src, dst): link in s.down,
                    lambda s, link=(src, dst): replace(s, down=s.down - {link}),
                    fair="weak",
                )
            )
    return Model(
        init=init,
        actions=actions,
        terminal=_delivered,  # nothing left to pull or heal: any other stop is a deadlock
        invariants={"no duplicate message": _no_duplicate, "only shared projects": _only_shared},
    )


def _every_outage() -> list[Net]:
    return [
        _start(frozenset(down))
        for k in range(len(LINKS) + 1)
        for down in itertools.combinations(LINKS, k)
    ]


def test_no_message_is_stored_twice_and_only_shared_projects_arrive():
    result = check(sync_model(_every_outage()))
    assert result.ok, f"{result.invariant}: {[step.action for step in result.trace]}"


def test_every_shared_message_arrives_after_the_links_heal():
    result = check_liveness(sync_model(_every_outage()), goal=_delivered)
    assert result.ok, getattr(result, "kind", None)


def test_without_guid_dedup_a_lost_cursor_stores_a_message_twice():
    result = check(sync_model([_start(ALL_UP)], dedup=False))
    assert not result.ok
    assert result.invariant == "no duplicate message"


def test_a_relay_sends_a_project_to_a_laptop_it_is_not_shared_with():
    result = check(sync_model([_start(ALL_UP)], relay=True))
    assert not result.ok
    assert result.invariant == "only shared projects"


def test_with_no_relay_a_link_that_stays_down_is_not_covered_by_the_third_laptop():
    # Laptop 2 never pulls from laptop 0. The path through laptop 1 is up, and is not used.
    down = frozenset({(0, 2)})
    result = check_liveness(sync_model([_start(down)], broken=down), goal=_delivered)
    assert not result.ok


# -- replay on the real code ------------------------------------------------ #

_NODE_IDS = ("laptop0", "laptop1", "laptop2")


class Buses:
    """3 real buses, one per laptop, with the pull cursors of each link."""

    def __init__(self, path, monkeypatch) -> None:
        # one folder per laptop for every trace: a folder per trace is hundreds of MB
        self.conns = []
        for n in NODES:
            shutil.rmtree(path / f"{n}", ignore_errors=True)
            monkeypatch.setenv("CABILDO_HOME", str(path / f"{n}"))
            self.conns.append(store.connect())
        self.cursors = [0] * len(LINKS)
        self.losses = 1
        for m, (origin, project) in enumerate(MESSAGES):
            store.post_message(
                self.conns[origin],
                from_session="s",
                from_handle=None,
                body=str(m),
                topic=f"proj:{project}",
                project=project,
            )
        for conn in self.conns:
            conn.commit()

    def apply(self, name: str) -> None:
        verb, src, dst = name.rsplit("_", 2)
        link = LINKS.index((int(src), int(dst)))
        if verb == "lose_cursor":
            self.cursors[link] = 0
            self.losses -= 1
            return
        rows, self.cursors[link] = lan.select_all(
            self.conns[int(src)],
            self.cursors[link],
            set(),
            _NODE_IDS[int(dst)],
            SHARE[int(src), int(dst)],
        )
        lan.merge_incoming(self.conns[int(dst)], rows)
        self.conns[int(dst)].commit()

    def project(self) -> Net:
        logs = tuple(
            tuple(int(r[0]) for r in conn.execute("SELECT body FROM messages ORDER BY id"))
            for conn in self.conns
        )
        return Net(logs, tuple(self.cursors), ALL_UP, self.losses)


SAMPLE = 50
"""The model has one trace per state, about 19000. Every 50th is replayed."""


def test_the_real_pull_makes_the_same_moves_as_the_model(tmp_path, monkeypatch):
    start = _start(ALL_UP)
    traces = generate_traces(sync_model([start]), cover="states")[::SAMPLE]
    assert {step.action for trace in traces for step in trace[1:]} == {
        f"{verb}_{src}_{dst}" for verb in ("pull", "lose_cursor") for src, dst in LINKS
    }

    def step(real: Buses | None, name: str) -> Buses | None:
        real = real or Buses(tmp_path, monkeypatch)
        real.apply(name)
        return real

    # start=None: replay compares it with the initial state before the first move
    result = replay(
        traces,
        step_fn=step,
        project=lambda real: start if real is None else real.project(),
        start=None,
    )
    assert result.ok, str(result)
    assert Buses(tmp_path, monkeypatch).project() == start
