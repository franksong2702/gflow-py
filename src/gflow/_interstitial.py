"""Recognize Google's traffic block pages, which carry no structured Flow risk code."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from urllib.parse import urljoin, urlsplit

import httpx

from ._mcp_pause import capture_risk
from .exceptions import RiskChallengedError

_BODY_MARKERS = ('id="captcha-form"', "unusual traffic from your computer network")


def is_block_url(url: str) -> bool:
    parts = urlsplit(url)
    host = parts.hostname or ""
    on_google = host == "google.com" or host.endswith(".google.com")
    return on_google and (parts.path == "/sorry" or parts.path.startswith("/sorry/"))


def is_block_body(status: int, text: str) -> bool:
    """Only error pages count. A normal Flow page can quote the same words in user content."""
    return status >= 400 and text.lstrip()[:1] == "<" and any(m in text for m in _BODY_MARKERS)


def stop_if_blocked(profile: str | None, url: str, *, status: int = 0, text: str = "") -> None:
    """Save a risk pause and raise when a response or page is a Google block page."""
    if not (is_block_url(url) or is_block_body(status, text)):
        return
    with capture_risk(profile):
        raise RiskChallengedError(
            "Google returned a traffic block page. Stop automated calls and review the account manually.",
            details={"cause": "TRAFFIC_BLOCK_PAGE"},
        )


def response_hook(profile: Callable[[], str | None]) -> Callable[[httpx.Response], Awaitable[None]]:
    """httpx hook that runs on every hop, so a redirect to the block page is never followed."""

    async def check(response: httpx.Response) -> None:
        target = str(response.request.url)
        if response.has_redirect_location:
            target = urljoin(target, response.headers["location"])
        text = ""
        if response.status_code >= 400 and "html" in response.headers.get("content-type", "html"):
            await response.aread()
            text = response.text
        stop_if_blocked(profile(), target, status=response.status_code, text=text)

    return check
