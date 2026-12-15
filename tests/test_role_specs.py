"""``[roles]`` entries: a string or a table with a limit."""

from __future__ import annotations

import pytest

from cabildo import config


@pytest.fixture
def node(monkeypatch):
    holder: dict = {}
    monkeypatch.setattr(config, "get", lambda *a, **k: holder.get("roles", {}))
    monkeypatch.setattr(config, "_repo_roles", lambda *a, **k: {})  # not the repo of the test run
    monkeypatch.setattr(config, "parent_config", lambda *a, **k: ("", {}))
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


# --------------------------------------------------------------------------- #
# path: the folders of the repo a role is about
# --------------------------------------------------------------------------- #
def _repo(tmp_path, monkeypatch, repo_toml: str, global_toml: str = ""):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text(global_toml)
    monkeypatch.setenv("CABILDO_HOME", str(home))
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "apps" / "api").mkdir(parents=True)
    (repo / "packages" / "core").mkdir(parents=True)
    (repo / ".cabildo").mkdir()
    (repo / ".cabildo" / "config.toml").write_text(repo_toml)
    return repo


def test_a_path_is_a_string_or_a_list_below_the_repo_root(tmp_path, monkeypatch):
    repo = _repo(
        tmp_path,
        monkeypatch,
        '[roles.api]\npath = "./apps/api/"\n'
        '[roles.core]\npath = ["packages/core", "apps/api", "packages/core"]\n',
    )
    specs = config.role_specs(str(repo / "apps"), "repo")
    assert specs["api"].paths == ("apps/api",)
    assert specs["core"].paths == ("packages/core", "apps/api")  # no duplicates, in order


@pytest.mark.parametrize("bad", ['"/etc"', '"../x"', '"a/../b"', "5", '["", 3, "/x"]', '""'])
def test_a_path_that_leaves_the_repo_or_is_not_text_is_dropped(tmp_path, monkeypatch, bad):
    repo = _repo(tmp_path, monkeypatch, f"[roles.api]\npath = {bad}\n")
    assert config.role_specs(str(repo), "repo")["api"].paths == ()


def test_a_path_in_the_global_file_is_ignored(tmp_path, monkeypatch):
    repo = _repo(
        tmp_path,
        monkeypatch,
        '[roles.api]\ntext = "Api."\n',
        global_toml='[roles.api]\npath = "apps/api"\n',
    )
    assert config.role_specs(str(repo), "repo")["api"].paths == ()


def test_start_dir_is_the_first_path_that_is_a_folder(tmp_path, monkeypatch):
    repo = _repo(tmp_path, monkeypatch, '[roles.api]\npath = ["missing", "apps/api"]\n')
    spec = config.role_specs(str(repo), "repo")["api"]
    assert spec.start_dir(str(repo)) == str(repo / "apps" / "api")
    assert config.Role("none").start_dir(str(repo)) == ""
    assert config.Role("gone", paths=("missing",)).start_dir(str(repo)) == ""


def test_a_worktree_reads_its_own_roles_and_folders(tmp_path, monkeypatch):
    repo = _repo(tmp_path, monkeypatch, '[roles.api]\npath = "apps/api"\n')
    tree = tmp_path / "wt"
    (tree / "apps" / "api").mkdir(parents=True)
    (tree / ".git").write_text("gitdir: elsewhere\n")  # a linked worktree has a .git file
    (tree / ".cabildo").mkdir()
    (tree / ".cabildo" / "config.toml").write_text('[roles.api]\npath = "apps/api"\n')
    spec = config.role_specs(str(tree / "apps"), "repo")["api"]
    assert spec.start_dir(str(tree)) == str(tree / "apps" / "api")
    assert repo.exists()
