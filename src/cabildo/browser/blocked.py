"""A site refused the agent's browser: say so, and give the tab to the person.

It reads only what the site answered (the status code and Cloudflare's header). It changes nothing
a site can see, and it never retries. A Cloudflare challenge page has its own wait, in ``server``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

_REFUSED = frozenset({403, 429})
_LOCAL = frozenset({"localhost", "127.0.0.1", "::1"})
_PAYMENT_HOST = "api.stripe.com"


@dataclass(frozen=True)
class Block:
    """One refusal by a site."""

    host: str
    status: int
    payment: bool

    def what(self) -> str:
        """The refusal in one line."""
        if self.payment:
            return f"Stripe refused a payment request (HTTP {self.status})"
        return f"{self.host} refused the page (HTTP {self.status})"

    def note(self) -> str:
        """What to tell the agent."""
        return (
            f"Blocked: {self.what()}. Do not retry, and do not fill or send this form. The human "
            "has the tab to finish by hand: ask them to say when they are done."
        )


def blocked_by(url: str, status: int, *, page: bool, headers: Mapping[str, str]) -> Block | None:
    """The refusal in one response, or None.

    Args:
        page: the response is the document of a tab, not a file or request of a page.
        headers: with lower case names, as Playwright gives them.
    """
    parts = urlsplit(url)
    host = parts.hostname or ""
    if host == _PAYMENT_HOST and parts.path.endswith("/confirm") and status >= 400:
        return Block(host, status, payment=True)
    if not page or status not in _REFUSED or host in _LOCAL:
        return None
    if headers.get("cf-mitigated") == "challenge":
        return None  # ``server.handoff`` waits for the person to pass it
    return Block(host, status, payment=False)
