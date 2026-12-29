"""A push interrupted after it reached origin is reported as pushed and not pushed twice."""

from __future__ import annotations

import subprocess

from cabildo import actions


def _git(cwd, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def test_a_push_that_reached_origin_does_not_run_again(home, tmp_path):
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    _git(work, "commit", "-q", "--allow-empty", "-m", "one")
    _git(work, "push", "-q", "origin", "HEAD:main")
    ctx = actions.Ctx(worker="w", allow_push=True, log=lambda *_: None)
    params = {"cwd": str(work), "target": "main", "_requeued": 1.0}
    result = actions.push(params, ctx)
    assert result["pushed"] is True
    assert result["sha"] == _git(work, "rev-parse", "HEAD")
    assert "before the daemon restarted" in result["reason"]
    assert [s["step"] for s in result["steps"]] == ["status", "fetch"]
