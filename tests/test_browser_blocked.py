"""BROWSER-9: a site refuses the agent's browser; the agent is told and the person takes over."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cabildo.browser import server
from cabildo.browser.blocked import Block, blocked_by

CONFIRM = "https://api.stripe.com/v1/payment_pages/cs_x/confirm"


@pytest.mark.parametrize(
    ("url", "status", "page", "headers", "found"),
    [
        ("https://a.test/", 403, True, {}, Block("a.test", 403, payment=False)),
        ("https://a.test/", 429, True, {}, Block("a.test", 429, payment=False)),
        (CONFIRM, 402, False, {}, Block("api.stripe.com", 402, payment=True)),
        (CONFIRM, 200, False, {}, None),
        ("https://a.test/x.png", 403, False, {}, None),
        ("http://127.0.0.1:8000/", 403, True, {}, None),
        ("https://a.test/", 403, True, {"cf-mitigated": "challenge"}, None),
    ],
)
def test_what_counts_as_a_block(
    url: str, status: int, page: bool, headers: dict[str, str], found: Block | None
) -> None:
    assert blocked_by(url, status, page=page, headers=headers) == found


def refused() -> Any:
    request = SimpleNamespace(is_navigation_request=lambda: False)
    return SimpleNamespace(request=request, url=CONFIRM, status=402, headers={})


class Held(server.Session):
    closed = 0

    async def close(self) -> None:
        self.closed += 1


def test_a_refused_payment_reaches_the_person_at_once_and_the_agent_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    told: list[str] = []
    monkeypatch.setattr(server.desktop, "notify", lambda _t, body, **_kw: told.append(body))
    session = Held(own="chrome", output_dir=tmp_path)
    mcp = server.build(session)
    session._on_response(refused())
    session._on_response(refused())
    assert len(told) == 1 and "HTTP 402" in told[0]

    async def call() -> str:
        return str(await mcp.call_tool("browser_console_messages", {}))

    first = asyncio.run(call())
    assert "Blocked: Stripe refused a payment request" in first and "by hand" in first
    assert session.closed == 1  # the agent let go of the person's tab
    assert "Blocked" not in asyncio.run(call())
