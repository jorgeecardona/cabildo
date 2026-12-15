"""Derives and writes the display label for a session."""

from __future__ import annotations

import re
import sqlite3


class LabelSource:
    PERSON = "person"
    SPAWN = "spawn"
    ROLE = "role"
    PROMPT = "prompt"


def sanitize(text: str, max_len: int = 40) -> str:
    """Remove control chars, strip, truncate at word boundary.

    Args:
        text: Input string.
        max_len: Maximum length of the returned string.

    Returns:
        Sanitized string, at most ``max_len`` characters.
    """
    text = re.sub(r"[\x00-\x1f\x7f]", " ", text).strip()
    if len(text) <= max_len:
        return text
    cut = text[:max_len]
    last_space = cut.rfind(" ")
    return (cut[:last_space] if last_space > max_len // 2 else cut).rstrip()


def _task_from_instance(instance_slug: str) -> str:
    """Convert instance slug to readable task.

    Strips a leading DD-MM-YYYY- date prefix and replaces hyphens with spaces.
    """
    slug = re.sub(r"^\d{2}-\d{2}-\d{4}-", "", instance_slug)
    return slug.replace("-", " ")


def compute_label(
    conn: sqlite3.Connection,
    session_id: str,
    role: str | None,
    tag: str | None,
) -> tuple[str, str] | None:
    """Compute ``(label, label_source)`` for a session, or ``None`` if no label can be derived.

    Does not check whether a person-set label already exists; the caller must
    skip sessions where ``label_source = 'person'``.

    Priority:
    1. ``spawns`` row: ``role · task``
    2. ``role`` column + ``tag`` as instance slug
    3. ``None`` (no label derivable)
    """
    row = conn.execute(
        "SELECT role, task, tag FROM spawns WHERE session_id = ? LIMIT 1",
        (session_id,),
    ).fetchone()
    if row:
        spawn_role = row["role"] or ""
        spawn_task = sanitize(row["task"] or "")
        if spawn_role and spawn_task:
            return f"{spawn_role} · {spawn_task}", LabelSource.SPAWN
        if spawn_role:
            return spawn_role, LabelSource.SPAWN

    if role:
        if tag:
            task = sanitize(_task_from_instance(tag))
            label = f"{role} · {task}" if task else role
        else:
            label = role
        return label, LabelSource.ROLE

    return None


def write_label_if_needed(conn: sqlite3.Connection, session_id: str) -> None:
    """Compute and write the label for a session, skipping person-set labels.

    Safe to call repeatedly: re-computes only when ``label_source`` is not
    ``'person'``, so a person rename is never overwritten.
    """
    row = conn.execute(
        "SELECT role, tag, label_source FROM sessions WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    if row is None:
        return
    if row["label_source"] == LabelSource.PERSON:
        return
    result = compute_label(conn, session_id, row["role"], row["tag"])
    if result is None:
        return
    label, source = result
    conn.execute(
        "UPDATE sessions SET label = ?, label_source = ? WHERE session_id = ?",
        (label, source, session_id),
    )
    conn.commit()
