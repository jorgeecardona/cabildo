"""The project and topics (rooms) of a session, read from the bus DB (D-1)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass

from cabildo import config, names, store


@dataclass(frozen=True)
class Rooms:
    """Where a session sits on the bus."""

    project: str | None
    topics: tuple[str, ...]
    # (topic, scope) for the topics whose posts go to paired machines; a topic not
    # listed is local (docs/channels.md)
    scopes: tuple[tuple[str, str], ...] = ()
    agent: str = ""  # the session's robot name on the bus
    handle: str = ""  # the @handle the session set for itself, without the @
    roles: tuple[str, ...] = ()  # the roles the session holds: ``set_role`` and tags
    # (role, preferred model) for each held role whose model is not the one this session runs
    off_model: tuple[tuple[str, str], ...] = ()
    # Display label from the bus sessions table (computed by the daemon or set by a person rename).
    bus_label: str = ""
    # The agent that created the conversation; "" for one a person started (LIFE-2).
    creator: str = ""


NO_ROOMS = Rooms(project=None, topics=())

# ids per query: under the 999-variable limit of SQLite before 3.32
CHUNK = 500


def label(r: Rooms) -> str:
    """The topics as ``#general #lan(shared) #proj:cabildo``, or an empty string for none.

    A topic whose posts go to paired machines shows its scope in parentheses, except scope
    ``project`` on a ``proj:`` topic, where the name already says it.
    """
    scope = dict(r.scopes)

    def one(t: str) -> str:
        s = scope.get(t)
        return f"#{t}({s})" if s and not (s == "project" and t.startswith("proj:")) else f"#{t}"

    return " ".join(one(t) for t in r.topics)


def load(session_ids: Iterable[str]) -> dict[str, Rooms]:
    """Rooms of the sessions the bus knows, by session id.

    Reads the DB read-only and never creates it. Returns an empty dict when there are no ids,
    no DB, or the DB cannot be read: the panel works without a bus.
    """
    ids = list(dict.fromkeys(session_ids))
    path = store.db_path()
    if not ids or not path.exists():
        return {}
    found: dict[str, Rooms] = {}
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        try:
            for start in range(0, len(ids), CHUNK):
                found.update(_load_chunk(conn, ids[start : start + CHUNK]))
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    return found


def load_creators(session_ids: Iterable[str]) -> dict[str, str]:
    """The creating agent of each conversation an agent created, by session id.

    A conversation a person started has no entry. Reads the DB read-only; an empty dict when
    there is no DB or it cannot be read.
    """
    ids = list(dict.fromkeys(session_ids))
    path = store.db_path()
    if not ids or not path.exists():
        return {}
    found: dict[str, str] = {}
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        try:
            for start in range(0, len(ids), CHUNK):
                chunk = ids[start : start + CHUNK]
                marks = ",".join("?" * len(chunk))
                found.update(
                    conn.execute(
                        "SELECT conversation, creator FROM conversations "
                        f"WHERE creator != '' AND conversation IN ({marks})",
                        chunk,
                    )
                )
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    return found


def _load_chunk(conn: sqlite3.Connection, ids: list[str]) -> dict[str, Rooms]:
    """Rooms of one batch of ids, small enough for SQLite's variable limit."""
    marks = ",".join("?" * len(ids))
    try:
        rows = conn.execute(
            "SELECT session_id, project_name, handle, model, cwd, label "
            f"FROM sessions WHERE session_id IN ({marks})",
            ids,
        ).fetchall()
        bus_labels = {r["session_id"]: r["label"] or "" for r in rows}
    except sqlite3.OperationalError:
        # DB at schema < 8: no label column yet.
        rows = conn.execute(
            "SELECT session_id, project_name, handle, model, cwd "
            f"FROM sessions WHERE session_id IN ({marks})",
            ids,
        ).fetchall()
        bus_labels = {}
    projects = {r["session_id"]: r["project_name"] for r in rows}
    handles = {r["session_id"]: r["handle"] or "" for r in rows}
    placed = {r["session_id"]: (r["cwd"], r["project_name"], r["model"]) for r in rows}
    topics: dict[str, list[str]] = {}
    for sid, topic in conn.execute(
        f"SELECT session_id, topic FROM subscriptions WHERE session_id IN ({marks})", ids
    ):
        topics.setdefault(sid, []).append(topic)
    scopes = _scopes(conn)
    out: dict[str, Rooms] = {}
    for sid in projects:
        mine = tuple(sorted(topics.get(sid, [])))
        away = tuple((t, scopes[t]) for t in mine if scopes.get(t, "local") != "local")
        held = tuple(sorted(store.held_roles(conn, sid)))
        cwd, project, model = placed[sid]
        off = _off_model(held, cwd, project, model)
        out[sid] = Rooms(
            projects[sid],
            mine,
            away,
            names.robot_name(sid),
            handles[sid],
            held,
            off,
            bus_labels.get(sid, ""),
        )
    return out


def _off_model(
    held: tuple[str, ...], cwd: str | None, project: str | None, model: str | None
) -> tuple[tuple[str, str], ...]:
    """The held roles whose preferred model is not the one the session runs."""
    if not held or not model:
        return ()
    specs = config.role_specs(cwd, project)
    return tuple((r, specs[r].model) for r in held if r in specs and specs[r].differs_from(model))


def _scopes(conn: sqlite3.Connection) -> dict[str, str]:
    """Scope by topic name. Empty for a DB from before the ``scope`` column."""
    try:
        return dict(conn.execute("SELECT name, scope FROM topics"))
    except sqlite3.OperationalError:
        return {}
