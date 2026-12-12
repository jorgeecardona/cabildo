"""``per``: one role held once for each value, such as ``researcher:onebit`` (instances)."""

from __future__ import annotations

import pytest

from cabildo import config, roles, store
from tests.conftest import make_session

SPECS = {
    "researcher": config.Role(
        "researcher",
        "Researches {project}. Writes results for {project} only.",
        max=1,
        keep=2,
        prompt="Read the board of {project}.",
        per="project",
    ),
    "pm": config.Role("pm", "Needs.", max=1, keep=1),
    "docs": config.Role("docs", "Docs."),
}


@pytest.fixture(autouse=True)
def _roster(monkeypatch):
    monkeypatch.setattr(config, "role_specs", lambda *a, **k: dict(SPECS))
    monkeypatch.setattr(config, "roles", lambda *a, **k: {n: r.text for n, r in SPECS.items()})


def _resolve(role: str):
    return config.resolve_role(role, "/repo/alpha", "alpha")


# --- the name of an instance --------------------------------------------------------------------


def test_a_bare_name_is_the_role_and_a_value_makes_an_instance() -> None:
    assert config.split_role("Researcher:OneBit") == ("researcher", "onebit")
    assert config.split_role("pm") == ("pm", "")
    assert _resolve("researcher") is SPECS["researcher"]
    found = _resolve("researcher:onebit")
    assert found is not None and found.name == "researcher:onebit"


def test_the_value_fills_the_label_in_the_text_and_the_prompt_and_keep_is_zero() -> None:
    found = _resolve("researcher:onebit")
    assert found is not None
    assert found.text == "Researches onebit. Writes results for onebit only."
    assert found.prompt == "Read the board of onebit."
    assert found.keep == 0 and found.max == 1


@pytest.mark.parametrize(
    "role", ["pm:x", "docs:any", "nobody:x", "researcher:two words", "researcher:"]
)
def test_a_colon_on_a_role_with_no_per_or_a_bad_value_is_a_freehand_string(role: str) -> None:
    found = _resolve(role)
    assert found is None or role.endswith(":")  # "researcher:" is the bare role


def test_a_value_may_have_dots_slashes_hashes_and_dashes() -> None:
    for value in ("epoch-3", "#75", "need-042", "apps/api", "v1.2"):
        assert _resolve(f"researcher:{value}") is not None


# --- holding an instance ------------------------------------------------------------------------


def test_max_counts_for_each_value(conn) -> None:
    make_session(conn, "a")
    make_session(conn, "b")
    make_session(conn, "c")
    assert store.take_role(conn, "a", "researcher:onebit") is None
    assert store.take_role(conn, "b", "researcher:small-models") is None
    refused = store.take_role(conn, "c", "researcher:onebit")
    assert refused is not None and "full" in refused and "researcher:onebit" in refused


def test_an_instance_is_held_by_set_role_and_found_by_the_exact_key(conn) -> None:
    make_session(conn, "a")
    store.take_role(conn, "a", "researcher:onebit")
    assert "researcher:onebit" in store.held_roles(conn, "a")
    assert [r["session_id"] for r in store.agents_with_role(conn, "researcher:onebit")] == ["a"]
    assert store.agents_with_role(conn, "researcher:other") == []


def test_a_tag_that_names_an_instance_holds_it(conn) -> None:
    make_session(conn, "a")
    conn.execute(
        "INSERT INTO session_tags(meta_key, op, tag, session_ids, at) VALUES (?,?,?,?,?)",
        ("k", "add", "researcher:onebit", '["a"]', 1.0),
    )
    conn.commit()
    assert store.tag_roles(conn, "a") == {
        "researcher:onebit": "Researches onebit. Writes results for onebit only."
    }


# --- the report ---------------------------------------------------------------------------------


def _rows(conn):
    return {r.name: r for r in roles.report(conn, "/repo/alpha", "alpha")}


def test_the_report_has_a_row_for_the_role_and_one_for_each_live_instance(conn) -> None:
    make_session(conn, "a", handle="ana")
    make_session(conn, "b", handle="bo")
    store.take_role(conn, "a", "researcher:onebit")
    store.take_role(conn, "b", "researcher:small-models")
    rows = roles.report(conn, "/repo/alpha", "alpha")
    assert [r.name for r in rows] == [
        "researcher",
        "researcher:onebit",
        "researcher:small-models",
        "pm",
        "docs",
    ]
    by = {r.name: r for r in rows}
    assert by["researcher"].keep == 0 and by["researcher"].gap == 0  # the daemon never fills it
    assert by["researcher:onebit"].instance and [
        h.name for h in by["researcher:onebit"].running
    ] == ["@ana"]


def test_the_lines_say_what_the_role_is_held_per(conn) -> None:
    make_session(conn, "a", handle="ana")
    store.take_role(conn, "a", "researcher:onebit")
    rows = _rows(conn)
    assert roles.line(rows["researcher"]).startswith("researcher 0/1 · per project")
    assert roles.line(rows["researcher:onebit"]) == "researcher:onebit 1/1 · held by @ana"


def test_a_plain_role_is_reported_as_before(conn) -> None:
    assert roles.line(_rows(conn)["pm"]) == "pm 0/1 · keep 1 · 1 short"
