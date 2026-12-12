"""``[roles]`` entries: a string or a table with a limit."""

from __future__ import annotations

import pytest

from cabildo import config


@pytest.fixture
def node(monkeypatch):
    holder: dict = {}
    monkeypatch.setattr(config, "get", lambda *a, **k: holder.get("roles", {}))
    return holder


def test_a_string_entry_is_a_role_with_no_limit(node):
    node["roles"] = {"Docs": "Owns docs/."}
    assert config.role_specs() == {"docs": config.Role("docs", "Owns docs/.")}
    assert config.roles() == {"docs": "Owns docs/."}


def test_a_table_entry_carries_the_fields(node):
    node["roles"] = {
        "pm": {"text": "Needs.", "max": 1, "keep": 1, "model": "opus", "prompt": "Start."}
    }
    assert config.role_specs()["pm"] == config.Role("pm", "Needs.", 1, 1, "opus", "Start.")
    assert config.roles() == {"pm": "Needs."}


def test_defaults_when_a_field_is_missing(node):
    node["roles"] = {"reviewer": {"text": "Reviews."}}
    assert config.role_specs()["reviewer"] == config.Role("reviewer", "Reviews.")


@pytest.mark.parametrize("bad", [-1, 0, "3", 2.5, True, None, [1]])
def test_a_bad_number_means_no_limit(node, bad):
    node["roles"] = {"x": {"max": bad, "keep": bad}}
    assert config.role_specs()["x"].max == 0
    assert config.role_specs()["x"].keep == 0


def test_keep_is_lowered_to_max(node):
    node["roles"] = {"x": {"max": 2, "keep": 5}}
    assert config.role_specs()["x"].keep == 2


def test_bad_text_and_other_entry_types_are_ignored(node):
    node["roles"] = {"a": {"text": 5, "model": 1, "prompt": []}, "b": 3, "c": ["x"], " ": "z"}
    assert set(config.role_specs()) == {"a"}
    assert config.role_specs()["a"] == config.Role("a")


def test_a_roles_value_that_is_not_a_table_gives_nothing(node):
    node["roles"] = "pm"
    assert config.role_specs() == {}


@pytest.mark.parametrize(
    ("preferred", "running", "differs"),
    [
        ("opus", "claude-opus-5-5", False),
        ("OPUS", "claude-opus-5-5", False),
        ("opus", "claude-sonnet-5-5", True),
        ("claude-opus-5-5", "claude-opus-5-5", False),
        ("fable", "claude-sonnet-5-5[1m]", True),
        ("", "claude-sonnet-5-5", False),
        ("opus", "", False),
        ("opus", None, False),
    ],
)
def test_a_session_differs_from_the_preferred_model_only_when_both_are_known(
    preferred, running, differs
):
    assert config.Role("pm", model=preferred).differs_from(running) is differs
