"""The large-context warning: a session that reads a lot on every turn is told once in a while."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cabildo import config, notify, store, transcript
from tests.conftest import make_session


def _line(**usage: int) -> str:
    return json.dumps({"type": "assistant", "message": {"usage": usage}}) + "\n"


def _write(path: Path, *lines: str) -> Path:
    path.write_text("".join(lines))
    return path


def test_the_context_is_input_plus_cache_read_plus_cache_write_of_the_newest_turn(tmp_path):
    path = _write(
        tmp_path / "t.jsonl",
        _line(input_tokens=5, cache_read_input_tokens=900_000, cache_creation_input_tokens=0),
        _line(input_tokens=3, cache_read_input_tokens=300_000, cache_creation_input_tokens=2_000),
    )
    assert transcript.context_tokens(path) == 302_003


def test_a_synthetic_zero_usage_record_is_skipped(tmp_path):
    path = _write(
        tmp_path / "t.jsonl",
        _line(input_tokens=1, cache_read_input_tokens=120_000),
        _line(input_tokens=0, output_tokens=0),
        "not json\n",
    )
    assert transcript.context_tokens(path) == 120_001


def test_a_missing_or_empty_transcript_is_zero(tmp_path):
    assert transcript.context_tokens(tmp_path / "none.jsonl") == 0
    assert transcript.context_tokens(_write(tmp_path / "e.jsonl")) == 0


def test_the_warning_names_the_size_and_what_to_do(conn):
    make_session(conn, "s1")
    text = notify.context_text(conn, "s1", 354_000, 250_000, 1800)
    assert text and "354k tokens" in text
    assert "`end_session`" in text and "/compact" in text


def test_no_warning_below_the_limit_or_when_off(conn):
    make_session(conn, "s1")
    assert notify.context_text(conn, "s1", 249_999, 250_000, 1800) is None
    assert notify.context_text(conn, "s1", 900_000, 0, 1800) is None
    assert notify.context_text(conn, "s1", 900_000, 250_000, 0) is None


def test_the_warning_repeats_once_per_interval(conn, monkeypatch):
    make_session(conn, "s1")
    now = [1000.0]
    monkeypatch.setattr(store, "_now", lambda: now[0])
    assert notify.context_text(conn, "s1", 300_000, 250_000, 1800)
    now[0] += 1799
    assert notify.context_text(conn, "s1", 300_000, 250_000, 1800) is None
    now[0] += 2
    assert notify.context_text(conn, "s1", 300_000, 250_000, 1800)


def test_a_session_below_the_limit_is_not_stamped(conn):
    make_session(conn, "s1")
    notify.context_text(conn, "s1", 10_000, 250_000, 1800)
    row = conn.execute("SELECT context_warned_at FROM sessions WHERE session_id='s1'").fetchone()
    assert row[0] is None  # so the first big turn still warns


@pytest.mark.parametrize(
    ("table", "expected"),
    [
        ("", (250_000, 1800.0)),
        ("[context]\nwarn_tokens = 100000\ninterval_s = 60\n", (100_000, 60.0)),
        ("[context]\nwarn_tokens = 0\n", (0, 1800.0)),
        ('[context]\nwarn_tokens = "lots"\n', (250_000, 1800.0)),
    ],
)
def test_the_limit_and_the_interval_come_from_the_context_table(
    tmp_path, monkeypatch, table, expected
):
    (tmp_path / "config.toml").write_text(table)
    monkeypatch.setenv("CABILDO_HOME", str(tmp_path))
    assert config.context_warning() == expected


def test_the_prompt_hook_warns_from_the_transcript_it_is_given(conn, tmp_path, monkeypatch):
    from cabildo.hooks import prompt_submit

    make_session(conn, "s1")
    path = _write(tmp_path / "t.jsonl", _line(input_tokens=1, cache_read_input_tokens=400_000))
    monkeypatch.setattr(config, "context_warning", lambda *_a, **_k: (250_000, 1800.0))
    data = {"transcript_path": str(path)}
    assert "400k tokens" in (prompt_submit._context_line(conn, "s1", data, "/x", "x") or "")
    assert prompt_submit._context_line(conn, "s1", data, "/x", "x") is None  # once per interval
    assert prompt_submit._context_line(conn, "s1", {}, "/x", "x") is None  # no transcript path
