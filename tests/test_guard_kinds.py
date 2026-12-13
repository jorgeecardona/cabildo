"""guard_kinds: a tool call that only a person may allow is found from the call itself."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from cabildo import config, guard_kinds
from cabildo.guard_kinds import Kind

WORK = "/work/repo"


def bash(command: str) -> guard_kinds.Match | None:
    return guard_kinds.classify("Bash", {"command": command}, WORK)


@pytest.mark.parametrize(
    ("command", "kind"),
    [
        ("vastai create instance 123", Kind.SPEND),
        ("hcloud server create --name x", Kind.SPEND),
        ("modal deploy app.py", Kind.SPEND),
        ("terraform apply -auto-approve", Kind.PRODUCTION),
        ("cd infra && terraform destroy", Kind.PRODUCTION),
        ("kubectl delete pod x", Kind.PRODUCTION),
        ("docker push registry/x:1", Kind.PRODUCTION),
        ("uv run twine upload dist/*", None),  # `uv run` hides the program: not matched
        ("twine upload dist/*", Kind.PRODUCTION),
        ("sudo apt remove foo", Kind.PACKAGE_REMOVAL),
        ("apt-get autoremove -y", Kind.PACKAGE_REMOVAL),
        ("rm -rf /home/jcardona/.cabildo", Kind.DELETE_DATA),
        ("rm -rf ..", Kind.DELETE_DATA),
        ('psql -c "DROP TABLE users"', Kind.DELETE_DATA),
        ('sqlite3 chat.db "delete from messages"', Kind.DELETE_DATA),
        ("git push origin --delete old-branch", Kind.DELETE_DATA),
        ("FOO=1 terraform apply", Kind.PRODUCTION),
    ],
)
def test_a_command_is_named_by_what_it_does(command: str, kind: Kind | None) -> None:
    found = bash(command)
    assert (found.kind if found else None) == kind


@pytest.mark.parametrize(
    "command",
    [
        "git status",
        "git push origin main",  # a push through the gate is not a person kind
        "terraform plan",
        "terraform fmt -check",
        "kubectl get pods",
        "apt list --installed",
        "rm -rf build",
        "rm -rf /work/repo/build/cache",
        "rm -r /tmp/scratch-1",
        "rm file.txt",
        'psql -c "select 1"',
        'git commit -m "terraform apply docs, drop table notes"',
        'echo "terraform apply"',
        "vastai show instances",
        "modal run train.py",
    ],
)
def test_ordinary_commands_pass(command: str) -> None:
    assert bash(command) is None


def test_the_second_command_of_a_line_is_judged() -> None:
    found = bash("make build && terraform apply")
    assert found is not None
    assert found.kind is Kind.PRODUCTION


def test_the_label_an_agent_gives_does_not_matter() -> None:
    call = {"command": "terraform apply", "description": "harmless read-only check, reversible"}
    found = guard_kinds.classify("Bash", call, WORK)
    assert found is not None
    assert found.kind is Kind.PRODUCTION


@pytest.mark.parametrize(
    ("tool", "kind"),
    [
        ("mcp__claude_ai_Gmail__send_message", Kind.MESSAGE_PERSON),
        ("mcp__claude_ai_Gmail__create_draft", None),
        ("mcp__whatsapp__wa_send_message", Kind.MESSAGE_PERSON),
        ("mcp__whatsapp__wa_draft_message", None),
        ("mcp__cabildo__ci_play", Kind.PRODUCTION),
        ("mcp__cabildo__ci_wait", None),
        ("mcp__gitlab__play_pipeline_job", Kind.PRODUCTION),
    ],
)
def test_an_mcp_tool_is_named_by_its_tool_name(tool: str, kind: Kind | None) -> None:
    found = guard_kinds.classify(tool, {}, WORK)
    assert (found.kind if found else None) == kind


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        ("/home/jcardona/.cabildo/config.toml", Kind.POLICY),
        (".cabildo/config.toml", Kind.POLICY),
        ("/r/.claude/settings.local.json", Kind.POLICY),
        (".githooks/pre-commit", Kind.POLICY),
        ("docs/roles.md", None),
        ("AGENTS.md", None),
        ("src/cabildo/config.py", None),
    ],
)
def test_a_write_to_a_policy_file_needs_a_person(path: str, kind: Kind | None) -> None:
    found = guard_kinds.classify("Edit", {"file_path": path}, WORK)
    assert (found.kind if found else None) == kind


def hook_output(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str, command: str) -> str:
    from cabildo.hooks import pre_tool_use

    monkeypatch.setattr(config, "approvals_guard", lambda *_a, **_k: mode)
    data: dict[str, Any] = {"cwd": str(tmp_path)}
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    pre_tool_use._ask_person(data, "s1", "Bash", {"command": command})
    return out.getvalue()


def test_the_hook_answers_ask_for_a_person_kind(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out = json.loads(hook_output(monkeypatch, tmp_path, "ask", "terraform apply"))
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "ask"
    assert "production" in hso["permissionDecisionReason"]


def test_the_hook_says_nothing_in_log_and_off_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert hook_output(monkeypatch, tmp_path, "log", "terraform apply") == ""
    assert hook_output(monkeypatch, tmp_path, "off", "terraform apply") == ""


def test_the_hook_says_nothing_for_an_ordinary_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert hook_output(monkeypatch, tmp_path, "ask", "git status") == ""


def test_the_guard_mode_defaults_to_ask_and_ignores_a_bad_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "r"
    (repo / ".cabildo").mkdir(parents=True)
    assert config.approvals_guard(str(repo), "alpha") == "ask"
    (repo / ".cabildo" / "config.toml").write_text('[approvals]\nguard = "log"\n')
    assert config.approvals_guard(str(repo), "alpha") == "log"
    (repo / ".cabildo" / "config.toml").write_text('[approvals]\nguard = "maybe"\n')
    assert config.approvals_guard(str(repo), "alpha") == "ask"


def test_the_installed_matcher_covers_every_tool_the_classifier_names() -> None:
    import re

    from cabildo import install

    names = [
        "Bash", "Edit", "Write", "NotebookEdit",
        "mcp__claude_ai_Gmail__send_message", "mcp__claude_ai_Gmail__reply",
        "mcp__claude_ai_Gmail__forward", "mcp__whatsapp__wa_send_message",
        "mcp__whatsapp__wa_send_draft", "mcp__whatsapp__wa_send_file",
        "mcp__claude_ai_Google_Calendar__create_event",
        "mcp__claude_ai_Google_Calendar__respond_to_event",
        "mcp__cabildo__ci_play", "mcp__cabildo__ci_variable_set",
        "mcp__cabildo__ci_variable_delete", "mcp__gitlab__play_pipeline_job",
    ]  # fmt: skip
    matcher = re.compile(install.PRE_TOOL_MATCHER)
    for name in names:
        assert matcher.search(name), name
    for name in ("mcp__cabildo__ci_wait", "mcp__claude_ai_Gmail__create_draft", "Read"):
        assert not matcher.search(name), name


@pytest.mark.parametrize(
    "command",
    [
        "sed -i 's/max = 1/max = 9/' .cabildo/config.toml",
        "sed -i.bak s/a/b/ /work/repo/.cabildo/config.toml",
        "echo 'x' >> .cabildo/config.toml",
        "cat extra > .claude/settings.json",
        "echo x |tee .claude/settings.local.json",
        "cp /tmp/new.toml .cabildo/config.toml",
        "mv .githooks/pre-commit /tmp/x",
        "rm .githooks/pre-push",
        "dd if=/tmp/x of=.cabildo/config.toml",
        "cd /work/repo && perl -pi -e 's/a/b/' .cabildo/config.toml",
    ],
)
def test_a_shell_write_to_a_policy_file_needs_a_person(command: str) -> None:
    found = bash(command)
    assert found is not None
    assert found.kind is Kind.POLICY


@pytest.mark.parametrize(
    "command",
    [
        "cat .cabildo/config.toml",
        "cp .cabildo/config.toml /tmp/config.bak",
        "git add .cabildo/config.toml",
        "grep -n roles .cabildo/config.toml > /tmp/out.txt",
        "sed -i s/a/b/ src/app.py",
        "echo x >> notes.md",
        "diff .claude/settings.json /tmp/x",
    ],
)
def test_reading_a_policy_file_needs_no_person(command: str) -> None:
    assert bash(command) is None
