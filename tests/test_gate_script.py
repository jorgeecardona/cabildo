"""The repo's gate and pre-push hook run each check once, and no code check for a push that
changes only documents (REL-16). Both scripts run here with stand-ins for their tools.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent


def _stub(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A git repo with this repo's two scripts. Each tool appends its arguments to ``ran``."""
    where = tmp_path / "repo"
    (where / "packages" / "vscode").mkdir(parents=True)
    for script in (".cabildo/gate.sh", ".githooks/pre-push"):
        (where / script).parent.mkdir(exist_ok=True)
        shutil.copy(ROOT / script, where / script)
    log = tmp_path / "ran"
    for name in ("uv", "pnpm", "make", "bin/python", "bin/prodc"):
        _stub(
            tmp_path / "tools" / name,
            f'echo "{name} $*" >> {log}\n'
            f'case "$*" in *"$STUB_FAIL"*) [ -n "$STUB_FAIL" ] && exit 1 ;; esac\nexit 0',
        )
    git = ["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    return where


def _run(repo: Path, script: str, **extra: str) -> tuple[subprocess.CompletedProcess[str], str]:
    tools = repo.parent / "tools"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "CABILDO_"))}
    env |= {"PATH": f"{tools}:{env['PATH']}", "PYTHON": str(tools / "bin" / "python")}
    env |= {"STUB_FAIL": "", **extra}
    done = subprocess.run(
        ["bash", script], cwd=repo, env=env, capture_output=True, text=True, check=False
    )
    log = repo.parent / "ran"
    return done, log.read_text() if log.exists() else ""


CHECKS = ("-m ruff check", "-m ruff format --check", "-m pyright", "-m pytest", "pnpm test")


def test_a_code_push_runs_every_check(repo) -> None:
    done, ran = _run(repo, ".cabildo/gate.sh", CABILDO_CHANGED_FILES="src/a.py\ndocs/a.md")

    assert done.returncode == 0, done.stderr
    assert all(check in ran for check in CHECKS)
    assert "--parallel=fork --parallel-workers=4" in ran


def test_one_failed_check_fails_the_gate(repo) -> None:
    done, _ = _run(repo, ".cabildo/gate.sh", STUB_FAIL="pyright")

    assert done.returncode != 0
    assert "== FAILED: typecheck" in done.stdout


def test_a_push_of_documents_runs_no_code_check(repo) -> None:
    changed = "product/needs/a.yaml\ndocs/a.md\nREADME.md"

    done, ran = _run(repo, ".cabildo/gate.sh", CABILDO_CHANGED_FILES=changed)

    assert done.returncode == 0, done.stderr
    assert "bin/prodc lint" in ran
    assert not any(check in ran for check in CHECKS)


def test_the_hook_does_not_repeat_the_checks_of_a_daemon_push(repo) -> None:
    done, ran = _run(repo, ".githooks/pre-push", CABILDO_GITHOOK_BYPASS="1")
    assert done.returncode == 0 and "make" not in ran

    done, ran = _run(repo, ".githooks/pre-push")
    assert done.returncode == 0 and "make check" in ran


def test_a_lint_error_stops_a_push_of_documents(repo) -> None:
    done, _ = _run(repo, ".cabildo/gate.sh", CABILDO_CHANGED_FILES="docs/a.md", STUB_FAIL="lint")

    assert done.returncode != 0
