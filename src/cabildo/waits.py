"""Wait until something is true: the shared poll loop, and the wait for a URL to answer.

The MCP wait tools use it, so an agent does not write a ``sleep`` loop in a shell.
"""

from __future__ import annotations

import asyncio
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

# Claude Code ends a stdio MCP call that sends nothing for 30 minutes
MAX_WAIT_S = 29 * 60
READ_BYTES = 1_000_000  # how much of a reply ``contains`` searches
BODY_CHARS = 2_000  # how much of it a probe keeps
REQUEST_S = 20.0

Sleep = Callable[[float], Awaitable[None]]


class WaitError(RuntimeError):
    """The wait was asked for something it cannot do."""


async def until[T](
    fetch: Callable[[], T],
    done: Callable[[T], bool],
    *,
    limit_s: float,
    every: float,
    sleep: Sleep = asyncio.sleep,
    now: Callable[[], float] = time.monotonic,
) -> T:
    """Call ``fetch`` until ``done`` accepts its answer or the time is up; return the last one.

    ``limit_s`` is cut to ``MAX_WAIT_S``. ``fetch`` runs once at least, and in a thread.
    """
    limit_s = min(limit_s, MAX_WAIT_S)
    start = now()
    while True:
        found = await asyncio.to_thread(fetch)
        waited = now() - start
        if done(found) or waited >= limit_s:
            return found
        await sleep(max(min(every, limit_s - waited), 1.0))


@dataclass(frozen=True)
class Probe:
    """One GET of a URL. ``status`` is None when no reply came, and ``error`` says why."""

    status: int | None
    body: str
    matched: bool
    error: str = ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        """Hand a 3xx reply to the caller instead of following it."""


def opener(*, follow_redirects: bool) -> urllib.request.OpenerDirector:
    """An opener that follows redirects or returns them."""
    handlers = () if follow_redirects else (_NoRedirect(),)
    return urllib.request.build_opener(*handlers)


def probe(url: str, status: int, pattern: re.Pattern[str] | None, *, follow: bool) -> Probe:
    """GET ``url`` once. It matches when the status is ``status`` and ``pattern`` is found."""
    try:
        try:
            reply = opener(follow_redirects=follow).open(url, timeout=REQUEST_S)
        except urllib.error.HTTPError as e:
            reply = e  # a reply with a status of 3xx, 4xx or 5xx
        with reply:
            code = int(reply.getcode() or 0)
            body = reply.read(READ_BYTES).decode("utf-8", "replace")
    except (OSError, ValueError) as e:  # URLError is an OSError
        return Probe(None, "", matched=False, error=str(getattr(e, "reason", e))[:300])
    found = pattern.search(body) if pattern else None
    start = max(found.start() - BODY_CHARS // 2, 0) if found else 0
    matched = code == status and (pattern is None or found is not None)
    return Probe(code, body[start : start + BODY_CHARS], matched=matched)


def checked(url: str, contains: str | None) -> re.Pattern[str] | None:
    """Refuse a URL that is not plain HTTP, and compile ``contains``.

    Raises:
        WaitError: not ``http`` or ``https``, a user or password in the URL, or a bad pattern.
    """
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise WaitError("url must start with http:// or https://")
    if parts.username or parts.password:
        raise WaitError("url must not hold a user or a password")
    try:
        return None if contains is None else re.compile(contains)
    except re.error as e:
        raise WaitError(f"bad contains pattern: {e}") from e
