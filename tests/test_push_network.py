"""A push that cannot reach the remote is tried again, and says the network is the reason."""

from __future__ import annotations

import pytest

from cabildo import actions
from tests.test_push_verification import identity, repo  # noqa: F401 (fixtures)

DNS = "fatal: unable to access: Temporary failure in name resolution"


def answers(*results: tuple[int, str]):
    left = list(results)
    return lambda *_a, **_k: left.pop(0)


def test_a_fetch_that_fails_for_the_network_is_tried_again(monkeypatch: pytest.MonkeyPatch):
    pauses: list[float] = []
    monkeypatch.setattr(actions.time, "sleep", pauses.append)
    git = answers(
        (128, DNS), (128, "ssh: connect to host x port 22: Connection timed out"), (0, "")
    )
    assert actions._fetch(git, "origin", "main", "/r") == (0, "")
    assert pauses == list(actions._FETCH_PAUSES[:2])


def test_a_fetch_that_fails_for_another_reason_is_not_tried_again(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(actions.time, "sleep", lambda _s: pytest.fail("paused"))
    git = answers((128, "fatal: couldn't find remote ref main"))
    assert actions._fetch(git, "origin", "main", "/r")[0] == 128


def test_a_push_with_no_network_says_so(repo, identity, monkeypatch: pytest.MonkeyPatch):  # noqa: F811
    _origin, work, _sha = repo
    real = actions.git

    def git(args, cwd, *more, **kw):
        return (128, DNS) if args[0] == "fetch" else real(args, cwd, *more, **kw)

    monkeypatch.setattr(actions, "git", git)
    monkeypatch.setattr(actions, "_FETCH_PAUSES", (0.0,))
    ctx = actions.Ctx(worker="t", allow_push=True)
    result = actions.push({"cwd": str(work), "target": "main"}, ctx)
    assert "network error, tried 2 times" in result["reason"]
    assert "Your code is not the cause" in result["reason"]
