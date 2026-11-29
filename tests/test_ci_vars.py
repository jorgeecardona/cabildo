"""CI/CD variables: where the value comes from, what is sent, and what never comes back."""

from __future__ import annotations

import io
import json
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from cabildo import ci, ci_vars, gitlab, mcp_server
from cabildo.ci_watch import GitlabRepo

REPO = GitlabRepo("gitlab.com", "g/p")
SECRET = "s3cret-value"  # noqa: S105


class FakeGitlab:
    """A project's variables in memory; records every request that changes them."""

    def __init__(self, *rows: dict[str, Any]) -> None:
        self.rows = list(rows)
        self.writes: list[tuple[str, str, dict[str, Any] | None]] = []

    def __call__(
        self, host: str, endpoint: str, method: str = "GET", body: dict[str, Any] | None = None
    ) -> object:
        path = endpoint.removeprefix("projects/g%2Fp/")
        if method == "GET":
            page = int(path.rpartition("page=")[2])
            return self.rows[(page - 1) * 100 : page * 100]
        self.writes.append((method, path, body))
        if method == "DELETE":
            return None
        return {"key": "TOKEN", "environment_scope": "*", **(body or {})}


@pytest.fixture
def fake(monkeypatch, tmp_path: Path) -> FakeGitlab:
    """The MCP tools talk to a fake project, and the human allows everything."""
    fake = FakeGitlab()
    monkeypatch.setattr(ci, "repo_here", lambda _cwd: REPO)
    monkeypatch.setattr(gitlab, "api", fake)
    monkeypatch.setattr(mcp_server, "_human_allows", lambda _what: True)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    return fake


def test_list_follows_pages_and_drops_values() -> None:
    fake = FakeGitlab(*({"key": f"K{i}", "value": SECRET} for i in range(101)))
    found = ci_vars.variables(REPO, call=fake)
    assert len(found) == 101
    assert SECRET not in repr(found)


def test_create_from_env_file_sends_the_value_in_the_body(fake, tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(f"TOKEN={SECRET}\n")
    out = mcp_server.ci_variable_set("TOKEN", env_file=".env", masked=True)
    assert out["ok"] is True
    assert out["created"] is True
    assert SECRET not in json.dumps(out)
    assert fake.writes == [
        (
            "POST",
            "variables",
            {
                "raw": True,
                "masked": True,
                "value": SECRET,
                "key": "TOKEN",
                "environment_scope": "*",
            },
        )
    ]


def test_update_keeps_flags_and_picks_the_scope(fake, tmp_path: Path) -> None:
    fake.rows = [{"key": "TOKEN", "environment_scope": "production", "variable_type": "env_var"}]
    (tmp_path / "token").write_text(f"{SECRET}\n")
    out = mcp_server.ci_variable_set("TOKEN", value_file="token", environment_scope="production")
    assert out["created"] is False
    assert fake.writes == [
        (
            "PUT",
            "variables/TOKEN?filter%5Benvironment_scope%5D=production",
            {"value": SECRET},
        )
    ]


def test_file_variable_keeps_the_final_newline(fake, tmp_path: Path) -> None:
    (tmp_path / "key.pem").write_text("line\n")
    mcp_server.ci_variable_set("TOKEN", value_file="key.pem", variable_type="file")
    body = fake.writes[0][2]
    assert body is not None
    assert body["value"] == "line\n"


def test_popup_names_the_source_and_not_the_value(fake, monkeypatch) -> None:
    asked: list[str] = []
    monkeypatch.setattr(mcp_server, "_human_allows", lambda what: bool(asked.append(what)))
    out = mcp_server.ci_variable_set("TOKEN", value=SECRET)
    assert out["ok"] is False
    assert "Create CI/CD variable TOKEN" in asked[0]
    assert SECRET not in asked[0]
    assert fake.writes == []


@pytest.mark.parametrize("given", [{}, {"value": "a", "env_file": ".env"}])
def test_exactly_one_source(fake, given: dict[str, str]) -> None:
    out = mcp_server.ci_variable_set("TOKEN", **given)
    assert "exactly one" in out["error"]
    assert fake.writes == []


def test_bad_key_is_refused(fake) -> None:
    assert mcp_server.ci_variable_set("a/b", value="x")["ok"] is False
    assert fake.writes == []


def test_delete(fake) -> None:
    assert mcp_server.ci_variable_delete("TOKEN")["ok"] is False
    fake.rows = [{"key": "TOKEN", "environment_scope": "*"}]
    assert mcp_server.ci_variable_delete("TOKEN")["ok"] is True
    assert fake.writes == [("DELETE", "variables/TOKEN?filter%5Benvironment_scope%5D=%2A", None)]


def test_github_is_refused() -> None:
    with pytest.raises(ci.CiError, match="GitLab only"):
        ci_vars.variables(GitlabRepo("github.com", "o/r"))


def test_an_error_reply_never_shows_the_value(monkeypatch) -> None:
    sent: list[Any] = []

    def refuse(req: Any, timeout: float) -> object:
        sent.append(req)
        reply = json.dumps({"message": {"value": [f"{SECRET} is invalid"]}}).encode()
        raise urllib.error.HTTPError(req.full_url, 400, "Bad", Message(), io.BytesIO(reply))

    monkeypatch.setenv("GITLAB_TOKEN", "t")
    monkeypatch.setattr(gitlab.urllib.request, "urlopen", refuse)
    new = ci_vars.Source(ci_vars.onepassword.Secret(SECRET), "test")
    with pytest.raises(ci.CiError) as caught:
        ci_vars.store(REPO, "TOKEN", "*", new, ci_vars.Settings(), None)
    assert "is invalid" in str(caught.value)
    assert SECRET not in str(caught.value)
    assert SECRET not in sent[0].full_url
    assert json.loads(sent[0].data)["value"] == SECRET
