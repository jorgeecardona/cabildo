"""``[roles.<name>.ask]`` parsing: ``Role.asks`` field."""

from __future__ import annotations

import pytest

from cabildo import config


@pytest.fixture
def node(monkeypatch):
    holder: dict = {}
    monkeypatch.setattr(config, "get", lambda *a, **k: holder.get("roles", {}))
    return holder


def test_ask_table_becomes_asks_tuple(node):
    node["roles"] = {"on-call": {"text": ".", "ask": {"product": "What to build next"}}}
    role = config.role_specs()["on-call"]
    assert role.asks == (config.Ask("product", "What to build next"),)


def test_person_key_is_kept_as_is(node):
    node["roles"] = {"qa": {"text": ".", "ask": {"person": "Whether to block the release"}}}
    role = config.role_specs()["qa"]
    assert role.asks == (config.Ask("person", "Whether to block the release"),)


def test_wrong_value_type_is_ignored(node):
    node["roles"] = {"qa": {"text": ".", "ask": {"product": 42, "eng": "Real question"}}}
    role = config.role_specs()["qa"]
    assert role.asks == (config.Ask("eng", "Real question"),)


def test_wrong_key_type_is_ignored(node):
    node["roles"] = {"qa": {"text": ".", "ask": {1: "question", "eng": "Real"}}}
    role = config.role_specs()["qa"]
    assert role.asks == (config.Ask("eng", "Real"),)


def test_about_is_cut_at_ask_max(node):
    long = "x" * (config.ASK_MAX + 10)
    node["roles"] = {"qa": {"text": ".", "ask": {"eng": long}}}
    role = config.role_specs()["qa"]
    assert role.asks[0].about == "x" * config.ASK_MAX


def test_newlines_in_about_are_collapsed(node):
    node["roles"] = {"qa": {"text": ".", "ask": {"eng": "line one\nline two"}}}
    role = config.role_specs()["qa"]
    assert "\n" not in role.asks[0].about
    assert "line one" in role.asks[0].about
    assert "line two" in role.asks[0].about


def test_capped_at_ask_lines(node):
    ask = {f"role{i}": f"question {i}" for i in range(config.ASK_LINES + 3)}
    node["roles"] = {"qa": {"text": ".", "ask": ask}}
    role = config.role_specs()["qa"]
    assert len(role.asks) == config.ASK_LINES


def test_no_ask_table_means_empty_tuple(node):
    node["roles"] = {"qa": {"text": "."}}
    role = config.role_specs()["qa"]
    assert role.asks == ()


def test_ask_table_not_a_dict_is_ignored(node):
    node["roles"] = {"qa": {"text": ".", "ask": "not a dict"}}
    role = config.role_specs()["qa"]
    assert role.asks == ()


def test_ask_key_is_normalized(node):
    node["roles"] = {"qa": {"text": ".", "ask": {"  ENG  ": "Real question"}}}
    role = config.role_specs()["qa"]
    assert role.asks[0].role == "eng"
