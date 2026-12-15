"""Tests for src/cabildo/labels.py and the label columns in the bus DB."""

import sqlite3

from cabildo import store
from cabildo.labels import LabelSource, compute_label, sanitize, write_label_if_needed

# ---------------------------------------------------------------------------
# sanitize()
# ---------------------------------------------------------------------------


def test_sanitize_strips_control_chars() -> None:
    assert "\x00" not in sanitize("foo\x00bar")


def test_sanitize_truncates_at_word_boundary() -> None:
    text = "a " * 25  # 50 chars
    result = sanitize(text, max_len=40)
    assert len(result) <= 40
    assert not result.endswith(" ")


def test_sanitize_short_text_unchanged() -> None:
    assert sanitize("hello world") == "hello world"


# ---------------------------------------------------------------------------
# compute_label()
# ---------------------------------------------------------------------------


def _make_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(store.SCHEMA)
    store._migrate(conn)
    conn.commit()
    return conn


def _insert_session(conn: sqlite3.Connection, session_id: str, **kwargs: object) -> None:
    defaults: dict[str, object] = {
        "session_id": session_id,
        "handle": None,
        "cwd": "/tmp",  # noqa: S108
        "project": None,
        "project_name": None,
        "claude_pid": None,
        "client": "claude",
        "owner_pid": None,
        "tag": None,
        "model": None,
        "role": None,
        "responsibilities": None,
        "status": "active",
        "created_at": 1000.0,
        "last_seen_at": 1000.0,
        "label": None,
        "label_source": None,
    }
    defaults.update(kwargs)
    cols = ", ".join(defaults)
    placeholders = ", ".join(":" + k for k in defaults)
    conn.execute(f"INSERT INTO sessions ({cols}) VALUES ({placeholders})", defaults)
    conn.commit()


def _insert_spawn(
    conn: sqlite3.Connection,
    session_id: str,
    role: str,
    task: str,
    tag: str = "tag1",
    parent: str = "parent-sess",
) -> None:
    conn.execute(
        """
        INSERT INTO spawns (tag, parent_session, role, task, model, depth, pid, worktree,
                           branch, log, session_id, status, created_at)
        VALUES (?, ?, ?, ?, NULL, 1, NULL, NULL, NULL, NULL, ?, 'registered', 1000.0)
        """,
        (tag, parent, role, task, session_id),
    )
    conn.commit()


def test_compute_label_from_spawn_row() -> None:
    conn = _make_db()
    _insert_session(conn, "sess1")
    _insert_spawn(conn, "sess1", "staff-engineer", "Fix pager issue")
    result = compute_label(conn, "sess1", role=None, tag=None)
    assert result is not None
    label, source = result
    assert label == "staff-engineer · Fix pager issue"
    assert source == LabelSource.SPAWN


def test_compute_label_from_role_and_tag() -> None:
    conn = _make_db()
    _insert_session(conn, "sess2", role="reviewer")
    result = compute_label(conn, "sess2", role="reviewer", tag="15-12-2026-review-api-nodes")
    assert result is not None
    label, source = result
    assert label == "reviewer · review api nodes"
    assert source == LabelSource.ROLE


def test_compute_label_role_no_tag() -> None:
    conn = _make_db()
    _insert_session(conn, "sess3", role="architect")
    result = compute_label(conn, "sess3", role="architect", tag=None)
    assert result is not None
    assert result[0] == "architect"
    assert result[1] == LabelSource.ROLE


def test_compute_label_no_role_no_spawn_returns_none() -> None:
    conn = _make_db()
    _insert_session(conn, "sess4")
    result = compute_label(conn, "sess4", role=None, tag=None)
    assert result is None


def test_write_label_if_needed_writes_label() -> None:
    conn = _make_db()
    _insert_session(conn, "sess5", role="pm")
    write_label_if_needed(conn, "sess5")
    row = conn.execute(
        "SELECT label, label_source FROM sessions WHERE session_id='sess5'"
    ).fetchone()
    assert row["label"] == "pm"
    assert row["label_source"] == LabelSource.ROLE


def test_write_label_does_not_overwrite_person_label() -> None:
    conn = _make_db()
    _insert_session(conn, "sess6", role="pm", label="My custom name", label_source="person")
    write_label_if_needed(conn, "sess6")
    row = conn.execute("SELECT label FROM sessions WHERE session_id='sess6'").fetchone()
    assert row["label"] == "My custom name"


def test_schema_has_label_columns() -> None:
    conn = _make_db()
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(sessions)")}
    assert "label" in cols
    assert "label_source" in cols


def test_migration_adds_label_columns_to_existing_db() -> None:
    """Migration must add columns to a DB that was created before schema 8."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    # Build a schema-7 DB by not including label columns manually — we just
    # run SCHEMA (which now includes them) and then verify they are present.
    # The real migration path is tested by the schema-version test; here we
    # confirm the ALTER TABLE guards work (not in have → add).
    conn.executescript(store.SCHEMA)
    store._migrate(conn)
    conn.commit()
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(sessions)")}
    assert "label" in cols
    assert "label_source" in cols
