"""``url_wait``, ``intent_wait`` and ``ci_pipelines``."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from cabildo import ci, mcp_server, store, waits
from cabildo.ci_watch import GitlabRepo

REPO = GitlabRepo("gitlab.com", "g/p")


def test_until_returns_the_last_answer_at_the_time_limit() -> None:
    clock = [0.0]
    tries: list[float] = []

    async def sleep(seconds: float) -> None:
        clock[0] += seconds

    def fetch() -> int:
        tries.append(clock[0])
        return len(tries)

    found = asyncio.run(
        waits.until(
            fetch, lambda _n: False, limit_s=25, every=10, sleep=sleep, now=lambda: clock[0]
        )
    )
    assert (found, tries) == (4, [0, 10, 20, 25])


class Handler(BaseHTTPRequestHandler):
    """``/ready`` says 503 once and then 200; ``/moved`` redirects to it."""

    hits = 0

    def do_GET(self) -> None:
        if self.path == "/moved":
            self.send_response(302)
            self.send_header("Location", "/ready")
            self.end_headers()
            return
        type(self).hits += 1
        self.send_response(503 if type(self).hits == 1 else 200)
        self.end_headers()
        self.wfile.write(b"x" * 5000 + b' {"version": "abc123"}')

    def log_message(self, format: str, *args: Any) -> None:
        """Keep the test output quiet."""


@pytest.fixture
def server(monkeypatch) -> Iterator[str]:
    for name in ("http_proxy", "HTTP_PROXY"):
        monkeypatch.delenv(name, raising=False)
    Handler.hits = 0
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()
    httpd.server_close()


def test_url_wait_retries_until_status_and_text_match(server: str) -> None:
    out = asyncio.run(
        mcp_server.url_wait(f"{server}/ready", contains="abc123", interval_s=1, timeout_s=10)
    )
    assert (out["matched"], out["last_status"]) == (True, 200)
    assert "abc123" in out["body"]  # the excerpt is around the match
    assert len(out["body"]) <= waits.BODY_CHARS
    assert Handler.hits == 2


def test_url_wait_reports_the_last_try(server: str) -> None:
    out = asyncio.run(mcp_server.url_wait(f"{server}/ready", contains="nope", timeout_s=0))
    assert (out["matched"], out["last_status"]) == (False, 503)


def test_redirects_are_followed_only_on_request(server: str) -> None:
    Handler.hits = 1
    assert waits.probe(f"{server}/moved", 302, None, follow=False).matched
    assert waits.probe(f"{server}/moved", 200, None, follow=True).matched


def test_no_reply_is_an_error_and_not_a_crash() -> None:
    found = waits.probe("http://127.0.0.1:1/", 200, None, follow=False)
    assert (found.status, found.matched) == (None, False)
    assert found.error


@pytest.mark.parametrize(
    ("url", "contains"),
    [("file:///etc/passwd", None), ("http://me:pw@host/", None), ("http://host/", "(")],
)
def test_url_wait_refuses(url: str, contains: str | None) -> None:
    assert asyncio.run(mcp_server.url_wait(url, contains=contains))["ok"] is False


def _queue(status: str, result: dict[str, Any]) -> int:
    with store.connect() as conn:
        done = conn.execute(
            "INSERT INTO intents(created_at, from_session, action, params, status, result) "
            "VALUES (0, 's', 'push', '{}', ?, ?)",
            (status, json.dumps(result)),
        )
        conn.commit()
        return int(done.lastrowid or 0)


@pytest.fixture
def bus(home, monkeypatch) -> None:
    """The throwaway bus of ``conftest.home``, and a caller that needs no session."""
    assert store.db_path().is_relative_to(home)  # never the user's real bus
    monkeypatch.setattr(mcp_server, "_me", lambda _conn: "s")


def test_intent_wait_returns_the_pushed_sha(bus) -> None:
    intent = _queue("done", {"ok": True, "pushed": True, "sha": "abc", "steps": [{"rc": 1}]})
    out = asyncio.run(mcp_server.intent_wait(intent))
    assert (out["done"], out["sha"], out["failed_step"]) == (True, "abc", None)


def test_intent_wait_returns_the_failed_step(bus) -> None:
    steps = [{"step": "gate", "rc": 1, "out": "boom"}, {"step": "cleanup", "rc": 0, "out": ""}]
    intent = _queue("failed", {"ok": False, "steps": steps})
    out = asyncio.run(mcp_server.intent_wait(intent))
    assert out["failed_step"] == steps[0]


def test_intent_wait_times_out_and_refuses_an_unknown_id(bus) -> None:
    out = asyncio.run(mcp_server.intent_wait(_queue("running", {}), timeout_s=0))
    assert (out["done"], out["status"]) == (False, "running")
    assert asyncio.run(mcp_server.intent_wait(999))["ok"] is False


def test_pipelines_sends_the_filters_to_gitlab() -> None:
    asked: list[str] = []

    def call(_host: str, endpoint: str, _method: str = "GET", _body: object = None) -> object:
        asked.append(endpoint)
        return [{"id": 3, "status": "failed", "ref": "main", "source": "schedule"}]

    found = ci.pipelines(REPO, status="failed", source="schedule", limit=5, call=call)
    assert asked == ["projects/g%2Fp/pipelines?per_page=5&source=schedule&status=failed"]
    assert (found[0].id, found[0].source) == (3, "schedule")
    with pytest.raises(ci.CiError, match="limit"):
        ci.pipelines(REPO, limit=0, call=call)


def test_pipelines_maps_the_filters_to_github() -> None:
    asked: list[str] = []

    def call(_host: str, endpoint: str, _method: str = "GET", _body: object = None) -> object:
        asked.append(endpoint)
        run = {"id": 4, "status": "completed", "conclusion": "failure", "head_branch": "main"}
        return {"workflow_runs": [run]}

    found = ci.pipelines(GitlabRepo("github.com", "o/r"), ref="main", status="failed", call=call)
    assert asked == ["repos/o/r/actions/runs?per_page=10&branch=main&status=failure"]
    assert (found[0].status, found[0].ref) == ("failed", "main")
