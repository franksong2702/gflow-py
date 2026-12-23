"""Recognize Google's traffic block pages, which carry no structured Flow risk code."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from ._mcp_pause import capture_risk, persist_risk
from .exceptions import RiskChallengedError

_GOOGLE = ("google.com", "googleapis.com", "googleusercontent.com", "gstatic.com")
# User text inside a Flow page is escaped, so this raw tag only occurs in the real form.
_FORM = re.compile(
    r"""<form\b[^>]*?\sid\s*=\s*(?:"captcha-form"|'captcha-form'|captcha-form(?=[\s/>]))""", re.IGNORECASE
)
_PHRASE = "unusual traffic from your computer network"


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def is_google_url(url: str) -> bool:
    host = _host(url)
    return any(host == root or host.endswith("." + root) for root in _GOOGLE)


def is_block_url(url: str) -> bool:
    host = _host(url)
    if host != "google.com" and not host.endswith(".google.com"):
        return False
    path = urlsplit(url).path
    return path == "/sorry" or path.startswith("/sorry/")


def is_block_body(status: int, text: str) -> bool:
    """A captcha form counts at any status. The plain sentence counts only on an error page."""
    if text.lstrip()[:1] != "<":
        return False
    return bool(_FORM.search(text)) or (status >= 400 and _PHRASE in text)


def _blocked() -> RiskChallengedError:
    return RiskChallengedError(
        "Google returned a traffic block page. Stop automated calls and review the account manually.",
        details={"cause": "TRAFFIC_BLOCK_PAGE"},
    )


def stop_if_blocked(profile: str | None, url: str, *, status: int = 0, text: str = "") -> None:
    """Save a risk pause and raise when a response or page is a Google block page."""
    if is_block_url(url) or is_block_body(status, text):
        with capture_risk(profile):
            raise _blocked()


def response_hook(profile: Callable[[], str | None]) -> Callable[[httpx.Response], Awaitable[None]]:
    """httpx hook that runs on every hop, so a redirect to the block page is never followed.

    Only HTML from Google is read here. Media bodies and other hosts are left untouched.
    """

    async def check(response: httpx.Response) -> None:
        url = str(response.request.url)
        stop_if_blocked(profile(), url)
        if response.has_redirect_location:
            stop_if_blocked(profile(), urljoin(url, response.headers["location"]))
        kind = response.headers.get("content-type", "").lower()
        textual = "html" in kind or (response.status_code >= 400 and (not kind or kind.startswith("text/")))
        if textual and is_google_url(url):
            await response.aread()
            stop_if_blocked(profile(), url, status=response.status_code, text=response.text)

    return check


class BrowserWatch:
    """Notice block pages from browser network events.

    A page's own ``fetch`` hides a cross-origin redirect behind a TypeError. The browser
    still reports the redirected request, so the stop does not depend on page script.
    The pause is saved as soon as the block is seen, whatever the caller does next.
    """

    def __init__(self, context: Any, profile: str | None) -> None:
        self._profile = profile
        self._error: RiskChallengedError | None = None
        context.on("request", self._request)

    def _request(self, request: Any) -> None:
        # Images and scripts are not an answer to this client's navigation or submission.
        if request.resource_type in ("document", "fetch", "xhr") and is_block_url(str(request.url)):
            self._error = _blocked()
            if self._profile:
                persist_risk(self._profile, self._error)

    def reset(self) -> None:
        """Forget a block whose saved pause the operator has cleared since."""
        self._error = None

    def check(self, *, charged: str = "no") -> None:
        if self._error is not None:
            if charged == "maybe":
                self._error.charged, self._error.next_action = "maybe", "reconcile"
            raise self._error

    @contextmanager
    def guard(self) -> Iterator[None]:
        """A block outranks whatever result or error the guarded steps end with."""
        try:
            yield
        except Exception:
            self.check()
            raise
        self.check()

    def _stop_if_blocked(self, url: str, **page: Any) -> None:
        """Remember a block read from the page too, so a failing cleanup cannot replace it."""
        try:
            stop_if_blocked(self._profile, url, **page)
        except RiskChallengedError as exc:
            self._error = exc
            raise

    async def goto(self, page: Any, url: str, **kwargs: Any) -> None:
        """Navigate, then look for a block before any login, readiness or retry logic runs."""
        with self.guard():
            response = await page.goto(url, **kwargs)
        self._stop_if_blocked(str(page.url))
        kind = (response.headers.get("content-type") or "").lower() if response is not None else ""
        if response is not None and (response.status >= 400 or "html" in kind) and is_google_url(str(response.url)):
            text = ""
            try:
                text = await asyncio.wait_for(response.text(), 10)
            except Exception:  # a page that moved on can lose its body; the events still count
                pass
            self.check()
            self._stop_if_blocked(str(response.url), status=response.status, text=text)
