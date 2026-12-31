"""The stored creation tree, changed only through its model (LIFE-2).

``creation.model`` says which changes are allowed. This module reads the columns ``creator``,
``keep`` and ``deleted_at`` of ``conversations`` and the open rows of ``life_sessions``, runs
``musil.machine.Machine`` on the agents that one change names, and gives the changed rows to
``lifetime_store``, the only writer of the table. An empty ``creator`` is the operator.

A session started by an older cabildo has no creator stored: callers that must still work
for it read its environment or the host record.

``creation`` imports ``musil``, so it is imported inside the functions (REL-13).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from typing import TYPE_CHECKING

from . import lifetime_store, store

if TYPE_CHECKING:
    from .creation import Tree


def as_creator(session_id: str | None) -> str:
    """The id as the tree writes it: ``""`` for the operator."""
    return "" if not session_id or session_id == store.HUMAN_SESSION else session_id


def creator_of(conn: sqlite3.Connection, conversation: str) -> str:
    """The agent that created ``conversation``, ``""`` for the operator."""
    row = conn.execute(
        "SELECT creator FROM conversations WHERE conversation=?", (conversation,)
    ).fetchone()
    return row["creator"] if row else ""


def kept(conn: sqlite3.Connection, conversation: str) -> bool:
    """Whether its creator or the operator said that cabildo must not end it (GC-5)."""
    row = conn.execute(
        "SELECT keep FROM conversations WHERE conversation=?", (conversation,)
    ).fetchone()
    return bool(row and row["keep"])


def children(conn: sqlite3.Connection, conversation: str) -> list[str]:
    """The agents whose creator is ``conversation``."""
    return [
        r["conversation"]
        for r in conn.execute(
            "SELECT conversation FROM conversations WHERE creator=? AND deleted_at IS NULL "
            "ORDER BY conversation",
            (conversation,),
        )
    ]


def load(
    conn: sqlite3.Connection,
    ids: Iterable[str],
    *,
    new: str = "",
    up: Iterable[str] = (),
    down: Iterable[str] = (),
) -> Tree:
    """The part of the tree that a change of ``ids`` reads: them, their ancestors and their
    direct children.

    ``new`` is left out while it has no row. ``up`` and ``down`` say which agents have a
    session when the caller knows better than the stored rows.
    """
    from .creation import Agent, Tree

    up, down = set(up), set(down)
    found: dict[str, Agent] = {}
    todo = [i for i in ids if i]
    for i in tuple(todo):
        todo += children(conn, i)
    while todo:
        each = todo.pop()
        if each in found:
            continue
        row = conn.execute(
            "SELECT creator, keep, deleted_at FROM conversations WHERE conversation=?", (each,)
        ).fetchone()
        if row is None and each == new:
            continue
        open_ = conn.execute(
            "SELECT 1 FROM life_sessions WHERE conversation=? AND ended_at IS NULL", (each,)
        ).fetchone()
        creator = row["creator"] if row else ""
        deleted = bool(row and row["deleted_at"] is not None)
        found[each] = Agent(
            each,
            creator=creator,
            session=not deleted and each not in down and (each in up or open_ is not None),
            keep=bool(row and row["keep"]),
            deleted=deleted,
        )
        if creator:
            todo.append(creator)
    return Tree().put(*found.values())


class _Store:
    """The ``musil.machine.Store`` of the part of the tree that one change reads."""

    def __init__(self, conn: sqlite3.Connection, ids: tuple[str, ...], **facts: object) -> None:
        self.conn = conn
        self.ids = ids
        self.facts = facts

    def load(self) -> Tree:
        return load(self.conn, self.ids, **self.facts)  # type: ignore[arg-type]

    def compare_and_set(self, expected: Tree, new: Tree) -> bool:
        self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self.load() != expected:
                self.conn.rollback()
                return False
            for agent in new.agents:
                if expected.get(agent.id) != agent:
                    lifetime_store.put_agent(
                        self.conn, agent.id, agent.creator, keep=agent.keep, deleted=agent.deleted
                    )
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise
        return True


def _apply(
    conn: sqlite3.Connection,
    verb: str,
    by: str,
    on: str,
    *,
    max_depth: int,
    new: str = "",
    up: Iterable[str] = (),
    down: Iterable[str] = (),
) -> None:
    from musil.machine import Machine

    from .creation import action_name, model

    ids = tuple(i for i in (by, on) if i)
    stored = _Store(conn, ids, new=new, up=tuple(up), down=tuple(down))
    Machine(model(ids, stored.load(), max_depth), stored).apply(action_name(verb, by, on))


def depth(conn: sqlite3.Connection, conversation: str) -> int:
    """How many agents are above ``conversation``: 0 when the operator started it."""
    conversation = as_creator(conversation)
    return load(conn, (conversation,)).depth(conversation) if conversation else 0


def create(
    conn: sqlite3.Connection,
    by: str,
    child: str,
    *,
    keep: bool = False,
    max_depth: int | None = None,
) -> None:
    """Record that ``by`` creates the agent ``child``, before its process starts.

    Raises:
        musil.machine.Refused: the depth limit, or ``child`` exists.
    """
    from .creation import MAX_DEPTH

    by = as_creator(by)
    limit = MAX_DEPTH if max_depth is None else max_depth
    _apply(conn, "create", by, child, max_depth=limit, new=child, up=(by,))
    if keep:
        _apply(conn, "keep", "", child, max_depth=limit)


def forget(conn: sqlite3.Connection, child: str) -> None:
    """The start failed: drop an agent that never had a session."""
    lifetime_store.drop_unstarted(conn, child)


def delete(conn: sqlite3.Connection, by: str, conversation: str) -> None:
    """Record the delete of an agent with no process. Its children go to its creator.

    Raises:
        musil.machine.Refused: ``by`` is neither its creator nor the operator.
    """
    from .creation import MAX_DEPTH

    by = as_creator(by)
    if load(conn, (conversation,)).get(conversation).deleted:  # type: ignore[union-attr]
        return
    _apply(conn, "delete", by, conversation, max_depth=MAX_DEPTH, up=(by,), down=(conversation,))


def replace(conn: sqlite3.Connection, old: str, new: str) -> None:
    """``new`` goes on with the work of ``old`` (``/clear``, ``restart``): it takes the
    creator, ``keep`` and the children.

    Raises:
        musil.machine.Refused: ``new`` already has a place in the tree.
    """
    from .creation import MAX_DEPTH

    _apply(conn, "replace", old, new, max_depth=MAX_DEPTH, new=new, down=(old,))
    for child in children(conn, new):
        store.post_message(
            conn,
            from_session=new,
            from_handle=None,
            to_session=child,
            body=f"Your creator goes on as session {new} (it was {old}). Send to that one.",
        )


def cleared(conn: sqlite3.Connection, new: str, pid: int) -> None:
    """``/clear``: the process ``pid`` ran another conversation until just now, and ``new``
    takes its place in the tree.
    """
    before = lifetime_store.previous(conn, new, pid)
    if before:
        replace(conn, before, new)


def asks(conn: sqlite3.Connection, conversation: str) -> str:
    """Who a question of ``conversation`` goes to: the nearest ancestor with a session, ``""``
    for the operator (ATTN-10).
    """
    return load(conn, (conversation,)).asks(conversation)


def report_to(conn: sqlite3.Connection, child: str, starter: str) -> str:
    """Who hears about ``child``: its nearest running ancestor, ``""`` for the operator.
    ``starter`` is the host's record of who started it, for a child with no creator stored.
    """
    return asks(conn, child) if creator_of(conn, child) else starter


def tell_operator_once(conn: sqlite3.Connection, child: str) -> None:
    """Say, once for each child and creator, that the child now asks the operator."""
    body = (
        f"Session {creator_of(conn, child)[:8]}, the creator of session {child[:8]}, has no "
        "session: its questions come to you."
    )
    if not conn.execute(
        "SELECT 1 FROM messages WHERE to_session=? AND body=?", (store.HUMAN_SESSION, body)
    ).fetchone():
        store.post_message(
            conn,
            from_session=child,
            from_handle=None,
            to_session=store.HUMAN_SESSION,
            body=body,
        )
