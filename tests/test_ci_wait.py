"""``ci_wait``, ``ci_log`` and the ``project`` parameter of the CI tools."""

from __future__ import annotations

import asyncio
import io
import urllib.request
from collections.abc import Callable
from typing import Any

import pytest

from cabildo import ci, github, gitlab, mcp_server
from cabildo.ci_watch import GitlabRepo

REPO = GitlabRepo("gitlab.com", "g/p")
LOG = (
    "section_start:1:step_script\r\x1b[0K$ pytest\r\n"
    "collected 3\n\nE   boom\nmore\nlast\nERROR: Job failed\n"
)


class FakeGitlab:
    """One pipeline that goes through ``statuses``, one poll each."""

    def __init__(self, *statuses: str) -> None:
        self.statuses = list(statuses)
        self.endpoints: list[str] = []

    def __call__(
        self, host: str, endpoint: str, method: str = "GET", body: object = None
    ) -> object:
        self.endpoints.append(endpoint)
        status = self.statuses[0] if self.statuses else "success"
        path = endpoint.split("/", 2)[2]
        if path.startswith("pipelines?"):
            return [{"id": 7}] if self.statuses else []
        if path == "pipelines/7":
            return {"id": 7, "status": status}
        if path.startswith("pipelines/7/jobs"):
            self.statuses = self.statuses[1:] or self.statuses
            return [
                {"id": 13, "name": "flaky", "status": "failed", "allow_failure": True},
                {"id": 11, "name": "test", "status": status},
            ]
        if path.endswith("/trace"):
            return LOG
        if path.startswith("jobs/11"):
            return {"id": 11, "name": "test", "status": status}
        raise AssertionError(path)


def run_wait(fake: Callable[[], Any], clock: list[float], timeout: float = 100) -> Any:
    async def sleep(seconds: float) -> None:
        clock[0] += seconds

    return asyncio.run(ci.wait(fake, limit_s=timeout, sleep=sleep, now=lambda: clock[0]))


def job(status: str) -> ci.Job:
    return ci.Job(1, "test", "test", status, "")


def test_wait_returns_when_the_status_is_final() -> None:
    answers = iter([None, job("pending"), job("running"), job("success")])
    clock = [0.0]
    assert run_wait(lambda: next(answers), clock) == job("success")
    assert clock[0] == 60


def test_wait_stops_at_the_timeout_with_the_running_answer() -> None:
    clock = [0.0]
    assert run_wait(lambda: job("running"), clock, timeout=50) == job("running")
    assert clock[0] == 50


def test_wait_gives_up_on_a_pipeline_that_never_appears() -> None:
    clock = [0.0]
    assert run_wait(lambda: None, clock, timeout=900) is None
    assert clock[0] == 120


def test_wait_survives_two_errors_and_not_three() -> None:
    def flaky(errors: int) -> Callable[[], ci.Job]:
        left = [errors]

        def fetch() -> ci.Job:
            if left[0]:
                left[0] -= 1
                raise ci.CiError("unreachable")
            return job("success")

        return fetch

    assert run_wait(flaky(2), [0.0]) == job("success")
    with pytest.raises(ci.CiError):
        run_wait(flaky(3), [0.0])


def test_excerpt_cleans_and_tails() -> None:
    part = ci.excerpt(LOG, tail=2)
    assert part.text == "last\nERROR: Job failed"
    assert (part.total_lines, part.matched, part.truncated) == (6, None, True)
    assert ci.excerpt(LOG).text.startswith("$ pytest\ncollected 3\n")


def test_excerpt_drops_runner_timestamps_and_joins_continuations() -> None:
    stamp = "2026-11-29T11:10:45.449312Z 00O"
    log = f"{stamp} section_start:1:cleanup\r\x1b[0K\n{stamp}+Cleaning up\n{stamp} Job succeeded\n"
    assert ci.excerpt(log).text == "Cleaning up\nJob succeeded"


def test_excerpt_grep_numbers_lines_and_separates_groups() -> None:
    part = ci.excerpt(LOG, grep="boom|Job failed", context=1)
    assert part.matched == 2
    assert part.text.splitlines() == [
        "2-collected 3",
        "3:E   boom",
        "4-more",
        "5-last",
        "6:ERROR: Job failed",
    ]
    assert ci.excerpt(LOG, grep="pytest|last", context=1).text.splitlines()[2] == "--"
    with pytest.raises(ci.CiError, match="bad grep"):
        ci.excerpt(LOG, grep="(")


def test_excerpt_is_capped() -> None:
    part = ci.excerpt("x" * (ci.LOG_CHARS * 2))
    assert len(part.text) == ci.LOG_CHARS
    assert part.truncated


@pytest.mark.parametrize("bad", ["https://evil.example/g/p", "git@evil:g/p", "g/../p", ""])
def test_a_project_cannot_name_a_host(bad: str) -> None:
    with pytest.raises(ci.CiError, match="project must be"):
        ci.named_repo(bad, REPO)


def _use(monkeypatch: pytest.MonkeyPatch, fake: FakeGitlab) -> None:
    monkeypatch.setattr(ci, "repo_here", lambda _cwd: REPO)
    monkeypatch.setattr(gitlab, "api", fake)


def test_mcp_wait_returns_the_failed_logs(monkeypatch) -> None:
    _use(monkeypatch, FakeGitlab("failed"))
    out = asyncio.run(mcp_server.ci_wait(pipeline_id=7))
    assert (out["done"], out["passed"]) == (True, False)
    assert [f["name"] for f in out["failed_logs"]] == ["test", "flaky"]
    assert "E   boom" in out["failed_logs"][0]["tail"]


def test_mcp_wait_on_a_job(monkeypatch) -> None:
    _use(monkeypatch, FakeGitlab("success"))
    out = asyncio.run(mcp_server.ci_wait(job_id=11))
    assert (out["done"], out["passed"], out["job"]["id"]) == (True, True, 11)
    assert out["failed_logs"] == []


def test_mcp_wait_refuses_two_targets(monkeypatch) -> None:
    _use(monkeypatch, FakeGitlab())
    out = asyncio.run(mcp_server.ci_wait(ref="main", job_id=1))
    assert "only one" in out["error"]


def test_mcp_log_by_name_in_another_project(monkeypatch) -> None:
    fake = FakeGitlab("success")
    _use(monkeypatch, fake)
    out = mcp_server.ci_log("test", grep="boom", project="other/app")
    assert out["text"] == "3:E   boom"
    assert fake.endpoints[0] == "projects/other%2Fapp/pipelines?per_page=1"
    assert fake.endpoints[-1] == "projects/other%2Fapp/jobs/11/trace"
    assert "jobs: test, flaky" in mcp_server.ci_log("nope", project="other/app")["error"]


def test_retry_in_another_project_needs_the_human(monkeypatch) -> None:
    fake = FakeGitlab()
    _use(monkeypatch, fake)
    monkeypatch.setattr(mcp_server, "_human_allows", lambda _what: False)
    assert mcp_server.ci_retry(11, project="other/app")["ok"] is False
    assert fake.endpoints == []


def test_the_schema_of_the_new_tools() -> None:
    tools = {t.name: t for t in asyncio.run(mcp_server.mcp.list_tools())}
    assert tools["ci_log"].input_schema["properties"]["job"] == {
        "anyOf": [{"type": "integer"}, {"type": "string"}]
    }
    assert "timeout_s" in tools["ci_wait"].input_schema["properties"]


def test_the_github_token_is_not_sent_to_a_redirect(monkeypatch) -> None:
    sent: list[urllib.request.Request] = []

    def answer(req: urllib.request.Request, timeout: float) -> io.BytesIO:
        sent.append(req)
        return io.BytesIO(b"plain log")

    monkeypatch.setenv("GH_TOKEN", "t")
    monkeypatch.setattr(github.urllib.request, "urlopen", answer)
    assert github.api("github.com", "repos/o/r/actions/jobs/1/logs") == "plain log"
    assert "Authorization" in sent[0].unredirected_hdrs
    assert "Authorization" not in sent[0].headers
