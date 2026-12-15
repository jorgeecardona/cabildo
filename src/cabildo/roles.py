"""The roles of a project: what ``[roles]`` declares, who holds each now, and who held it last.

Read-only. It counts live sessions on this machine, like the limit ``store.take_role`` enforces,
so ``over`` is true only when a person tagged a session past ``max``.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from . import config, store


@dataclass(frozen=True)
class Holder:
    """A session that holds a role, or held it last."""

    id: str
    name: str
    model: str = ""  # the model it runs, "" when the bus does not know


@dataclass(frozen=True)
class Row:
    """One declared role: its limits, the live holders, and the last holder not running now."""

    name: str
    text: str
    max: int
    keep: int
    running: tuple[Holder, ...]
    last: Holder | None = None
    model: str = ""  # the preferred model, "" for none
    paths: tuple[str, ...] = ()  # the folders of the repo the role is about
    per: str = ""  # what an instance is held for ("project", "epoch"); "" for a plain role
    instance: bool = False  # a row of one ``name:value`` held under a role that sets ``per``

    @property
    def gap(self) -> int:
        """How many sessions ``keep`` wants that are not running."""
        return max(self.keep - len(self.running), 0)

    @property
    def off_model(self) -> tuple[Holder, ...]:
        """The live holders that run a model other than the preferred one."""
        spec = config.Role(self.name, model=self.model)
        return tuple(h for h in self.running if spec.differs_from(h.model))

    @property
    def over(self) -> bool:
        """Whether more sessions hold the role than ``max`` allows."""
        return self.max > 0 and len(self.running) > self.max


def _holder(conn: sqlite3.Connection, session_id: str) -> Holder:
    row = store.get_session(conn, session_id)
    return Holder(
        session_id, store.display_name(row, session_id), (row["model"] if row else "") or ""
    )


def _project_of(conn: sqlite3.Connection, session_id: str) -> str:
    """The role key of the project a bus session belongs to; "" when it is not on the bus."""
    row = store.get_session(conn, session_id)
    return store.role_key(row["project_name"] or "") if row else ""


def _last(conn: sqlite3.Connection, role: str, project: str, running: set[str]) -> Holder | None:
    """The most recent holder of ``role`` in ``project`` that is not in ``running``.

    Two records say who held it: the ``role`` column of a session, and the tag log. The newest
    wins. A tag log entry names the whole conversation; its newest id on the bus is the one to
    continue.
    """
    best: tuple[float, str] | None = None
    for r in conn.execute(
        "SELECT session_id, last_seen_at FROM sessions WHERE role IS NOT NULL "
        "AND lower(trim(role))=? AND lower(trim(project_name))=? ORDER BY last_seen_at DESC",
        (role, project),
    ):
        if r["session_id"] not in running:
            best = (r["last_seen_at"], r["session_id"])
            break
    chains: dict[str, tuple[bool, float, list[str]]] = {}
    for r in conn.execute("SELECT * FROM session_tags ORDER BY id"):
        if store.role_key(r["tag"]) == role:
            chains[r["meta_key"]] = (r["op"] == "add", r["at"], json.loads(r["session_ids"]))
    for on, at, ids in chains.values():
        known = [i for i in ids if store.get_session(conn, i) is not None]
        if not on or not known or set(ids) & running or _project_of(conn, known[-1]) != project:
            continue
        if best is None or at > best[0]:
            best = (at, known[-1])
    return None if best is None else _holder(conn, best[1])


def report(conn: sqlite3.Connection, cwd: str | None, project_name: str | None) -> tuple[Row, ...]:
    """Every role ``[roles]`` declares for a project, in the order of the file."""
    if not project_name:
        return ()
    project = store.role_key(project_name)
    out: list[Row] = []
    for name, spec in config.role_specs(cwd, project_name).items():
        keep = 0 if spec.per or spec.inherited else spec.keep  # a parent keeps what it writes
        out.append(_row(conn, name, spec, project, project_name, keep=keep))
        if spec.per:
            for key in store.role_instances(conn, name, project_name, spec.group):
                found = config.resolve_role(key, cwd, project_name) or spec
                out.append(_row(conn, key, found, project, project_name, instance=True))
    return tuple(out)


def _row(
    conn: sqlite3.Connection,
    key: str,
    spec: config.Role,
    project: str,
    project_name: str,
    *,
    keep: int = 0,
    instance: bool = False,
) -> Row:
    holders = store.role_holders(conn, key, project_name, group=spec.group)
    running = tuple(_holder(conn, h["session_id"]) for h in holders)
    last = _last(conn, key, project, {h.id for h in running})
    return Row(
        key,
        spec.text,
        spec.max,
        keep if not instance else 0,
        running,
        last,
        spec.model,
        spec.paths,
        spec.per,
        instance,
    )


def line(row: Row) -> str:
    """One line for a role: ``pm 1/1``, ``backend 2/3 keep 1``, ``docs 0`` with the gap named."""
    limit = f"/{row.max}" if row.max else ""
    parts = [f"{row.name} {len(row.running)}{limit}"]
    if row.per and not row.instance:
        parts.append(f"per {row.per}")
    if row.keep:
        parts.append(f"keep {row.keep}")
    if row.over:
        parts.append("over the limit")
    if row.gap:
        parts.append(f"{row.gap} short")
    if row.model:
        parts.append(f"model {row.model}")
    if row.paths:
        parts.append(", ".join(row.paths))
    if row.running:
        off = {h.id for h in row.off_model}
        parts.append(
            "held by "
            + ", ".join(
                f"{h.name} ({h.model}, wants {row.model})" if h.id in off else h.name
                for h in row.running
            )
        )
    elif row.last:
        parts.append(f"last: {row.last.name}")
    return " · ".join(parts)


def text(project_name: str, rows: tuple[Row, ...]) -> str:
    """The rows of one project as lines of text."""
    if not rows:
        return f"{project_name}: no roles in [roles]"
    return "\n".join([f"{project_name}:", *(f"  {line(r)}" for r in rows)])


def invalid_asks(specs: dict[str, config.Role]) -> list[str]:
    """Ask targets that are not 'person' and not a declared role name in ``specs``."""
    warnings: list[str] = []
    for name, spec in specs.items():
        for ask in spec.asks:
            if ask.role != "person" and ask.role not in specs:
                warnings.append(f"{name}.ask.{ask.role}: not a declared role")
    return warnings


def ask_block(spec: config.Role) -> str:
    """A short text block naming the roles to ask and what for.

    Returns '' when the role has no asks.
    """
    if not spec.asks:
        return ""
    lines = [f"  {a.role}: {a.about}" for a in spec.asks]
    return "Who to ask:\n" + "\n".join(lines)
