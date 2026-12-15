"""A repo inherits the ``[roles]`` of the nearest ``.cabildo/config.toml`` above it."""

from __future__ import annotations

from pathlib import Path

import pytest

from cabildo import config, roles, roles_poke, store
from tests.conftest import make_session

PARENT = """
[roles]
autostart = true
lead = { text = "Leads.", max = 1, keep = 1 }
staff = { text = "Staff.", max = 1, poke = "1h" }
docs = "Docs."

[push]
mode = "manual"

[link]
friends = ["other"]

[project]
name = "oss-shared"
"""


def _repo(root: Path, name: str, body: str = "") -> Path:
    """A git repo folder ``name`` under ``root``, with a config file when ``body`` is given."""
    folder = root / name
    (folder / ".git").mkdir(parents=True)
    if body:
        (folder / ".cabildo").mkdir()
        (folder / ".cabildo" / "config.toml").write_text(body)
    return folder


@pytest.fixture
def oss(tmp_path: Path) -> Path:
    """A parent folder (not a repo) with a config, and two repos below it with none."""
    parent = tmp_path / "oss"
    (parent / ".cabildo").mkdir(parents=True)
    (parent / ".cabildo" / "config.toml").write_text(PARENT)
    _repo(parent, "musil")
    _repo(parent, "statsx")
    return parent


def _session(conn, sid: str, folder: Path, name: str) -> None:
    make_session(conn, sid, project=str(folder), project_name=name)


def test_a_child_inherits_the_roles_of_the_parent(oss):
    specs = config.role_specs(str(oss / "musil"), "musil")
    assert set(specs) == {"lead", "staff", "docs"}
    assert specs["lead"].max == 1
    assert specs["lead"].inherited
    assert specs["lead"].group == str(oss)


def test_the_repo_config_wins_for_a_role_it_writes(oss):
    folder = _repo(oss, "own", '[roles]\nlead = { text = "Mine.", max = 3 }\n')
    specs = config.role_specs(str(folder), "own")
    assert specs["lead"].max == 3
    assert specs["lead"].text == "Mine."
    assert not specs["lead"].inherited
    assert specs["lead"].group == str(folder)
    assert specs["staff"].inherited


def test_a_parent_table_is_not_inherited_except_roles(oss):
    cwd = str(oss / "musil")
    merged = config.load(cwd, "musil")
    assert "push" not in merged
    assert "link" not in merged
    assert "project" not in merged
    assert config.push_mode(cwd, "musil") != "manual"
    assert config.link_friends(cwd, "musil") == set()
    assert config.repo_project_name(cwd) is None


def test_a_parent_does_not_turn_on_autostart_for_a_child(oss):
    assert config.roles_autostart(str(oss), "oss")
    assert not config.roles_autostart(str(oss / "musil"), "musil")


def test_a_repo_with_no_parent_config_inherits_nothing(tmp_path):
    folder = _repo(tmp_path, "alone", '[roles]\nsolo = "Alone."\n')
    assert config.parent_config(str(folder)) == ("", {})
    specs = config.role_specs(str(folder), "alone")
    assert set(specs) == {"solo"}
    assert not specs["solo"].inherited


def test_the_machine_config_is_not_a_parent(tmp_path, monkeypatch):
    machine = tmp_path / "u" / ".cabildo"
    machine.mkdir(parents=True)
    (machine / "config.toml").write_text('[roles]\ngod = "Everywhere."\n')
    monkeypatch.setenv("CABILDO_HOME", str(machine))
    folder = _repo(tmp_path / "u", "repo")
    assert config.parent_config(str(folder)) == ("", {})


def test_the_nearest_parent_is_the_only_one(oss):
    mid = oss / "group"
    (mid / ".cabildo").mkdir(parents=True)
    (mid / ".cabildo" / "config.toml").write_text('[roles]\nmid = "Mid."\n')
    folder = _repo(mid, "deep")
    assert set(config.role_specs(str(folder), "deep")) == {"mid"}


def test_a_role_a_parent_writes_counts_across_its_children(oss, conn):
    _session(conn, "a", oss / "musil", "musil")
    _session(conn, "b", oss / "statsx", "statsx")
    assert store.take_role(conn, "a", "staff") is None
    why = store.take_role(conn, "b", "staff")
    assert why is not None
    assert "role 'staff' is full (1)" in why


def test_a_holder_in_the_parent_blocks_a_child_and_the_other_way(oss, conn):
    _session(conn, "top", oss, "oss")
    _session(conn, "kid", oss / "musil", "musil")
    assert store.take_role(conn, "kid", "staff") is None
    assert store.take_role(conn, "top", "staff") is not None
    conn.execute("UPDATE sessions SET status='ended' WHERE session_id='kid'")
    conn.commit()
    assert store.take_role(conn, "top", "staff") is None
    _session(conn, "kid2", oss / "musil", "musil")
    assert store.take_role(conn, "kid2", "staff") is not None


def test_an_instance_of_an_inherited_role_counts_across_children(oss, conn):
    (oss / ".cabildo" / "config.toml").write_text(
        '[roles]\nstaff = { text = "Staff {per}.", max = 1, per = "issue" }\n'
    )
    _session(conn, "a", oss / "musil", "musil")
    _session(conn, "b", oss / "statsx", "statsx")
    _session(conn, "c", oss / "statsx", "statsx")
    assert store.take_role(conn, "a", "staff:musil#12") is None
    assert store.take_role(conn, "b", "staff:musil#12") is not None
    assert store.take_role(conn, "c", "staff:statsx#3") is None


def test_a_role_the_child_writes_keeps_its_own_count(oss, conn):
    own = _repo(oss, "own", '[roles]\nlead = { text = "Mine.", max = 1 }\n')
    _session(conn, "a", oss / "musil", "musil")  # inherited lead, counted for the tree
    _session(conn, "b", own, "own")  # its own lead, counted for its project
    _session(conn, "c", own, "own")
    assert store.take_role(conn, "a", "lead") is None
    assert store.take_role(conn, "b", "lead") is None
    assert store.take_role(conn, "c", "lead") is not None


def test_a_child_report_keeps_nothing_and_the_parent_counts_the_children(oss, conn):
    _session(conn, "a", oss / "musil", "musil")
    store.take_role(conn, "a", "lead")
    child = {r.name: r for r in roles.report(conn, str(oss / "musil"), "musil")}
    assert child["lead"].keep == 0
    assert child["lead"].gap == 0
    top = {r.name: r for r in roles.report(conn, str(oss), "oss")}
    assert top["lead"].keep == 1
    assert [h.id for h in top["lead"].running] == ["a"]
    assert top["lead"].gap == 0


def test_only_the_parent_pokes_an_inherited_role(oss, conn, monkeypatch):
    _session(conn, "a", oss / "musil", "musil")
    store.take_role(conn, "a", "staff")
    sent: list[str] = []

    def poke(*args: object, **_: object) -> int:
        sent.append(str(args[3]))
        return 1

    monkeypatch.setattr(roles_poke.Supervisor, "_poke", poke)
    monkeypatch.setattr(roles_poke, "alive", lambda _row: True)
    sup = roles_poke.Supervisor(lambda _m: None)
    assert sup._project(conn, "musil", [str(oss / "musil")], 0.0) == 0
    assert sent == []
    holders = roles_poke.quiet_holders(conn, "staff", "oss", str(oss))
    assert [h["session_id"] for h in holders] == ["a"]
