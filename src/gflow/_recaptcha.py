"""Playwright-backed Enterprise reCAPTCHA & same-context Boq mutation executor for Google Flow."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
import logging
import os
import random
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ._request_trace import RequestTrace
from ._stats import event
from ._observe import guarded_write
from ._mcp_pause import capture_risk, check_profile
from . import _pacing
from ._interstitial import BrowserWatch, stop_if_blocked
from ._lease import ProfileLease
from ._storage_state import _load_playwright_storage_state
from ._rpc import BATCHEXECUTE_PATH, FLOW_BASE_URL, FlowHttpRpc, checked_frame
from .exceptions import (
    ERR_INVALID_INPUT,
    ERR_UPSTREAM_ERROR,
    AuthError,
    GFlowError,
    NotFoundError,
    ProfileLockedError,
    RateLimitedError,
    RiskChallengedError,
    RpcError,
    ValidationError,
)

logger = logging.getLogger(__name__)

MUTATION_INTERVAL_ENV = "GFLOW_MIN_MUTATION_INTERVAL"
HEADED_ENV = "GFLOW_HEADED"
PERSISTENT_PROFILE_ENV = "GFLOW_PERSISTENT_PROFILE"
BROWSER_ENGINE_ENV = "GFLOW_BROWSER_ENGINE"
ALLOW_BUNDLED_CHROMIUM_ENV = "GFLOW_ALLOW_BUNDLED_CHROMIUM"
DEFAULT_MIN_MUTATION_INTERVAL_SECONDS = 30.0
DEFAULT_MUTATION_JITTER_SECONDS = 5.0
MAX_SLOT_GAPS = 4  # give up on a contested write slot after this many gaps
MIN_SLOT_WAIT_SECONDS = 60.0


def _allow_bundled_chromium() -> bool:
    raw = (os.environ.get(ALLOW_BUNDLED_CHROMIUM_ENV) or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _resolve_browser_engine(explicit: str | None) -> str:
    raw = (explicit if explicit is not None else os.environ.get(BROWSER_ENGINE_ENV, "")).strip().lower()
    if not raw or raw == "playwright":
        return "playwright"
    if raw == "patchright":
        return "patchright"
    raise ValidationError(f"Unsupported browser engine {raw!r}. Use 'playwright' or 'patchright'.")


# System Chrome on a persistent profile must use the real macOS keychain ("Chrome Safe Storage").
# `gflow login` encrypts cookies with it (needed for iCloud passkeys / Touch ID); launching the same
# profile with Playwright's default `--use-mock-keychain` cannot decrypt them and looks logged out.
SYSTEM_CHROME_IGNORE_DEFAULT_ARGS: tuple[str, ...] = ("--use-mock-keychain", "--password-store=basic")


def persistent_launch_extras(channel: str | None) -> dict[str, Any]:
    """Extra ``launch_persistent_context`` kwargs shared by login, reCAPTCHA and re-mint paths."""
    if channel == "chrome":
        return {"ignore_default_args": list(SYSTEM_CHROME_IGNORE_DEFAULT_ARGS)}
    return {}


BROWSER_IDLE_ENV = "GFLOW_BROWSER_IDLE_SECONDS"
# Default 0 = keep the warm headed Chrome window open instead of repeatedly closing & re-popping it.
# Set GFLOW_BROWSER_IDLE_SECONDS=<seconds> to opt into automatic idle close.
DEFAULT_BROWSER_IDLE_SECONDS = 0.0


def _resolve_idle_seconds(explicit: float | None = None) -> float:
    """Seconds of inactivity before the warm browser is closed and its profile lease released (0 = never)."""
    if explicit is not None:
        return max(0.0, float(explicit))
    raw = (os.environ.get(BROWSER_IDLE_ENV) or "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return DEFAULT_BROWSER_IDLE_SECONDS


def _resolve_headless(explicit: bool | None) -> bool:
    raw = (os.environ.get(HEADED_ENV) or "").strip().lower()
    if explicit or (explicit is None and raw in ("0", "false", "no", "off")):
        raise ValidationError("Headless mode is disabled. Use a visible desktop browser and remove --headless or GFLOW_HEADED=0.")
    return False


def require_display() -> None:
    """Defer the GUI requirement until an operation actually needs a browser."""
    if sys.platform not in ("darwin", "win32") and not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
        raise ValidationError("A visible desktop browser is required. No display available. No browser was launched.")


def _persistent_profile_enabled() -> bool:
    raw = (os.environ.get(PERSISTENT_PROFILE_ENV) or "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    return True


def _resolve_min_mutation_interval(explicit: float | None) -> float:
    if explicit is not None:
        return max(0.0, float(explicit))
    raw = (os.environ.get(MUTATION_INTERVAL_ENV) or "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return DEFAULT_MIN_MUTATION_INTERVAL_SECONDS


def _charge_risk(rpc_id: str | None) -> str:
    """Only uploads are known to be free. Every other guarded write can use credits."""
    from ._proto import rpc_ids

    return "no" if rpc_id == rpc_ids.RPC_UPLOAD_IMAGE else "maybe"


def _parse_mutation_response(rpc_id: str, resp: dict[str, Any]) -> Any:
    try:
        return _decode_mutation_response(rpc_id, resp)
    except RiskChallengedError as exc:
        # A risk signal after sending a generation is not proof of a refund.
        # Keep pre-dispatch pauses, reads and uploads separate.
        if _charge_risk(rpc_id) == "maybe":
            exc.charged = "maybe"
            exc.next_action = "reconcile"
        raise


def _decode_mutation_response(rpc_id: str, resp: dict[str, Any]) -> Any:
    status = int(resp["status"])
    body_text = str(resp["text"])
    stop_if_blocked(None, str(resp.get("url") or ""), status=status, text=body_text)
    if status >= 400:
        checked_frame(rpc_id, body_text)
    if status in (401, 403):
        raise AuthError(
            f"AUTH_EXPIRED: Google Flow rejected session credentials on {rpc_id} (HTTP {status})."
        )
    if status == 429:
        raise RateLimitedError.from_http(rpc_id, resp.get("retry_after"))
    if status == 404:
        raise NotFoundError(f"Google Flow resource not found for {rpc_id} (HTTP 404).")
    if status >= 400:
        raise RpcError(
            f"Google Flow RPC {rpc_id} failed with HTTP {status}.",
            rpc_id=rpc_id,
            code=status,
            error_code=ERR_INVALID_INPUT if status == 400 else ERR_UPSTREAM_ERROR,
            retriable=status >= 500,
        )
    return FlowHttpRpc._parse_batchexecute(rpc_id, body_text)


class RecaptchaTokenProvider:
    """Maintains a warm Chrome page on `flow.google.com/project/<id>` to mint
    `grecaptcha.enterprise` tokens (`UPLOAD_IMAGE`, `IMAGE_GENERATION`, `VIDEO_GENERATION`)
    and execute reCAPTCHA-guarded mutations in the exact same browser TLS/cookie context.
    """

    def _guarded_event(self) -> str:
        if self.mcp_keepalive_scheduled is None:
            return "request_browser_guarded"
        return "guarded_mcp_scheduled" if self.mcp_keepalive_scheduled() else "guarded_mcp_idle"

    def __init__(
        self,
        storage_state_path: Path,
        *,
        default_sitekey: str | None = None,
        headless: bool | None = None,
        profile: str | None = None,
        min_mutation_interval: float | None = None,
        browser_profile_dir: Path | None = None,
        browser_engine: str | None = None,
        idle_seconds: float | None = None,
    ) -> None:
        self._storage_state_path = storage_state_path
        self._default_sitekey = default_sitekey
        self._idle_seconds = _resolve_idle_seconds(idle_seconds)
        self._idle_handle: asyncio.TimerHandle | None = None
        self._idle_task: asyncio.Task[None] | None = None
        self._last_used_ts: float = time.monotonic()
        self._profile = profile
        self.mcp_keepalive_scheduled: Callable[[], bool] | None = None
        self._headless = _resolve_headless(headless)
        self._min_mutation_interval = _resolve_min_mutation_interval(min_mutation_interval)
        self._browser_profile_dir = browser_profile_dir
        self._browser_engine = _resolve_browser_engine(browser_engine)
        self._last_mutation_ts: float | None = None
        self._lock = asyncio.Lock()
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._watch: BrowserWatch | None = None
        self._profile_lease: ProfileLease | None = None
        self._sitekey: str | None = default_sitekey
        self._wiz_meta: dict[str, str] = {}
        self._req_counter = random.randint(20000, 80000)

    async def _pace_unlocked(self) -> None:
        """Enforce polite spacing between back-to-back guarded mutations on the same session."""
        interval = self._min_mutation_interval
        if interval <= 0.0:
            return
        if self._last_mutation_ts is None:
            return
        target_gap = interval + random.uniform(0.0, min(DEFAULT_MUTATION_JITTER_SECONDS, interval * 0.25))
        elapsed = time.monotonic() - self._last_mutation_ts
        if elapsed < target_gap:
            await asyncio.sleep(target_gap - elapsed)

    async def _token_in_slot(self, page: Any, action: str) -> str | None:
        """Wait for the shared slot, mint, then claim. A lost race waits again with a new token."""
        interval = self._min_mutation_interval
        if interval <= 0.0 or not self._profile:
            return await self._mint_unlocked(page, action)
        gap = interval + random.uniform(0.0, min(DEFAULT_MUTATION_JITTER_SECONDS, interval * 0.25))
        deadline: float | None = None  # runs from the first real contention, so slow minting alone is fine
        while deadline is None or time.monotonic() < deadline:
            if (wait := _pacing.claim(gap, take=False)) <= 0:
                token = await self._mint_unlocked(page, action)
                if deadline is not None and time.monotonic() >= deadline:
                    break
                if (wait := _pacing.claim(gap)) <= 0:
                    return token
            if deadline is None:
                deadline = time.monotonic() + max(MIN_SLOT_WAIT_SECONDS, MAX_SLOT_GAPS * gap)
            await asyncio.sleep(wait)
            self._check_stops()
        raise GFlowError(
            "Other local gflow processes keep taking the write slot. Nothing was submitted.",
            retriable=False, charged="no", next_action="wait", details={"cause": "PACING_CONTENTION"},
        )

    async def _close_unlocked(self) -> None:
        for obj, method in (
            (self._context, "close"),
            (self._browser, "close"),
            (self._pw, "stop"),
        ):
            if obj is not None:
                try:
                    await getattr(obj, method)()
                except Exception:
                    pass
        if self._profile_lease is not None:
            try:
                self._profile_lease.release()
            except Exception:
                pass
            self._profile_lease = None
        self._page = None  # _watch stays, so callers can still read what it saw
        self._context = None
        self._browser = None
        self._pw = None
        self._wiz_meta = {}

    @property
    def browser_open(self) -> bool:
        return self._context is not None or self._browser is not None

    def _schedule_idle_close(self) -> None:
        """(Re)arm the idle timer that closes the warm browser and releases the profile lease.

        Uses ``loop.call_later`` (not an ``asyncio.sleep`` polling loop) so it can never spin.
        """
        self._last_used_ts = time.monotonic()
        if self._idle_seconds <= 0.0:
            return
        if self._idle_handle is not None:
            return  # the pending timer re-checks _last_used_ts when it fires
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._idle_handle = loop.call_later(self._idle_seconds, self._on_idle_timer)

    def _on_idle_timer(self) -> None:
        self._idle_handle = None
        remaining = self._idle_seconds - (time.monotonic() - self._last_used_ts)
        loop = asyncio.get_event_loop()
        if remaining > 0:
            self._idle_handle = loop.call_later(remaining, self._on_idle_timer)
            return
        if self._idle_task is None or self._idle_task.done():
            self._idle_task = loop.create_task(self._idle_close())

    async def _idle_close(self) -> None:
        try:
            async with self._lock:
                if time.monotonic() - self._last_used_ts < self._idle_seconds:
                    # Used again while we waited for the lock: re-arm instead of closing.
                    self._idle_handle = asyncio.get_running_loop().call_later(
                        self._idle_seconds, self._on_idle_timer
                    )
                    return
                if self.browser_open:
                    logger.info(
                        "Closing idle reCAPTCHA browser after %.0fs and releasing browser_profile lease.",
                        self._idle_seconds,
                    )
                await self._close_unlocked()
        except asyncio.CancelledError:
            pass

    def _cancel_idle_task(self) -> None:
        handle = self._idle_handle
        self._idle_handle = None
        if handle is not None:
            handle.cancel()
        task = self._idle_task
        self._idle_task = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def reset(self) -> None:
        """Drop the cached browser context so the next call reloads fresh cookies."""
        async with self._lock:
            await self._close_unlocked()

    @staticmethod
    def _is_unauthenticated_url(url: str) -> bool:
        if "accounts.google.com" in url or "ServiceLogin" in url:
            return True
        path = urlsplit(url).path.rstrip("/")
        return path == "/about" or path.startswith("/about/")

    async def _ensure_page(self, project_id: str | None = None) -> Any:
        if self._page is not None and not self._page.is_closed():
            if not self._is_unauthenticated_url(self._page.url):
                # If we opened `/?pli=1` earlier without a project_id and now have one, navigate once to `/project/<id>`
                if project_id and "/project/" not in self._page.url:
                    await self._navigate_and_wait_gre(f"{FLOW_BASE_URL}/project/{project_id}")
                return self._page
            await self._close_unlocked()
            # Closing can deliver a last event. Look before the old watch is dropped.
            self._check_stops()

        self._watch = None
        require_display()
        if self._browser_engine == "patchright":
            try:
                from patchright.async_api import async_playwright
            except ImportError as exc:
                raise GFlowError(
                    "Patchright engine requested (GFLOW_BROWSER_ENGINE=patchright) but patchright is not installed. "
                    "Install with: pip install 'gflow-py[patchright]' && patchright install chrome",
                    retriable=False,
                    charged="no",
                    next_action="fix_input",
                ) from exc
        else:
            try:
                from playwright.async_api import async_playwright
            except ImportError as exc:
                raise GFlowError(
                    "Playwright is required to mint Google Flow generation tokens. "
                    "Install with: pip install 'gflow-py[browser]' && playwright install chromium",
                    retriable=False,
                    charged="no",
                    next_action="fix_input",
                ) from exc

        state_dict = _load_playwright_storage_state(self._storage_state_path)
        self._pw = await async_playwright().start()
        launch_args = ["--disable-blink-features=AutomationControlled"]

        # Prefer reusing the profile's persistent browser_profile directory when available
        # so normal browser cache/storage continuity is preserved across runs.
        profile_dir = self._browser_profile_dir
        if profile_dir is None and self._storage_state_path.parent.is_dir():
            cand = self._storage_state_path.parent / "browser_profile"
            if cand.is_dir():
                profile_dir = cand

        self._browser = None
        self._context = None
        allow_bundled = _allow_bundled_chromium()
        channels: tuple[str | None, ...] = ("chrome", None) if allow_bundled else ("chrome",)

        if _persistent_profile_enabled() and profile_dir is not None and profile_dir.is_dir():
            lease = ProfileLease(profile_dir, purpose="recaptcha")
            try:
                await lease.aacquire()
            except ProfileLockedError:
                await self._close_unlocked()
                raise
            self._profile_lease = lease

            last_exc: Exception | None = None
            for ch in channels:
                try:
                    self._context = await self._pw.chromium.launch_persistent_context(
                        user_data_dir=str(profile_dir),
                        channel=ch,
                        headless=self._headless,
                        viewport={"width": 1440, "height": 900},
                        locale="en-US",
                        args=launch_args,
                        **persistent_launch_extras(ch),
                    )
                    break
                except Exception as exc:
                    last_exc = exc
                    logger.debug("Persistent browser_profile launch failed (channel=%r): %s", ch, type(exc).__name__)
                    self._context = None
            if self._context is None:
                await self._close_unlocked()
                raise GFlowError(
                    "Failed to launch system Chrome with the persistent profile. "
                    "Refusing to silently downgrade to bundled Chromium or an ephemeral profile "
                    "(which increases Google WAF/reCAPTCHA risk). Ensure Google Chrome is installed "
                    f"and no other Chrome window is holding this profile, or set {ALLOW_BUNDLED_CHROMIUM_ENV}=1 "
                    "to opt into bundled Chromium explicitly.",
                    retriable=False,
                    charged="no",
                    next_action="fix_input",
                    details={"allow_bundled_chromium": allow_bundled},
                ) from last_exc
            # Do NOT call add_cookies(state_dict["cookies"]) into a persistent browser_profile:
            # overwriting Chrome's native DBSC/PSIDTS cookies with separately rotated HTTP cookies
            # can cause Google to invalidate the entire session immediately.

        if self._context is None:
            last_exc = None
            for ch in channels:
                try:
                    launch_kwargs: dict[str, Any] = {
                        "headless": self._headless,
                        "args": launch_args,
                    }
                    if ch is not None:
                        launch_kwargs["channel"] = ch
                    self._browser = await self._pw.chromium.launch(**launch_kwargs)
                    break
                except Exception as exc:
                    last_exc = exc
                    logger.debug("Browser launch failed (channel=%r): %s", ch, type(exc).__name__)
                    self._browser = None
            if self._browser is None:
                await self._close_unlocked()
                raise GFlowError(
                    "Failed to launch system Chrome. "
                    "Refusing to silently downgrade to bundled Chromium. "
                    f"Install Google Chrome or set {ALLOW_BUNDLED_CHROMIUM_ENV}=1 explicitly.",
                    retriable=False,
                    charged="no",
                    next_action="fix_input",
                    details={"allow_bundled_chromium": allow_bundled},
                ) from last_exc
            self._context = await self._browser.new_context(
                storage_state=state_dict,
                viewport={"width": 1440, "height": 900},
                locale="en-US",
            )

        event(self._profile, "browser_headed")
        self._watch = BrowserWatch(self._context, self._profile)
        await self._context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        self._page = self._context.pages[0] if getattr(self._context, "pages", None) else await self._context.new_page()
        target_url = (
            f"{FLOW_BASE_URL}/project/{project_id}"
            if project_id
            else f"{FLOW_BASE_URL}/?pli=1"
        )
        self._check_stops()
        await self._navigate_and_wait_gre(target_url)
        return self._page

    async def _navigate_and_wait_gre(self, target_url: str) -> None:
        assert self._page is not None
        if self._watch is None:
            self._watch = BrowserWatch(self._context, self._profile)
        event(self._profile, "request_browser_navigation")
        await self._watch.goto(self._page, target_url, wait_until="domcontentloaded", timeout=45000)

        if self._is_unauthenticated_url(self._page.url):
            await self._close_unlocked()
            raise AuthError(
                "Google browser profile session expired. "
                "Run 'gflow login' for this profile on the host machine."
            )

        for _ in range(30):
            self._check_stops()
            if self._is_unauthenticated_url(self._page.url):
                await self._close_unlocked()
                raise AuthError(
                    "Google browser profile session expired. "
                    "Run 'gflow login' for this profile on the host machine."
                )
            ready = await self._page.evaluate(
                """() => {
                    const wiz = window.WIZ_global_data || {};
                    const ok = !!(window.grecaptcha && window.grecaptcha.enterprise && window.grecaptcha.enterprise.execute);
                    return {
                        ok,
                        sk: wiz.xZbWve || null,
                        at: wiz.SNlM0e || "",
                        fsid: wiz.FdrFJe || "",
                        bl: wiz.cfb2h || "",
                    };
                }"""
            )
            if ready.get("sk"):
                self._sitekey = ready["sk"]
            if ready.get("at") and ready.get("bl"):
                self._wiz_meta = {
                    "at": str(ready["at"]),
                    "fsid": str(ready.get("fsid") or ""),
                    "bl": str(ready["bl"]),
                }
            if ready.get("ok") and self._sitekey and self._wiz_meta.get("at"):
                break
            await asyncio.sleep(0.5)

        if not self._wiz_meta.get("at"):
            await self._close_unlocked()
            raise AuthError(
                "Google browser profile is not authenticated. "
                "Run 'gflow login' for this profile on the host machine."
            )

        sitekey = self._sitekey or self._default_sitekey
        has_gre = await self._page.evaluate(
            "() => !!(window.grecaptcha && window.grecaptcha.enterprise && window.grecaptcha.enterprise.execute)"
        )
        self._check_stops()
        if sitekey and not has_gre:
            await self._page.evaluate(
                """async ({ sk }) => {
                    await new Promise((resolve, reject) => {
                        const s = document.createElement('script');
                        const existing = document.querySelector('script[nonce]');
                        const pageNonce = existing ? (existing.nonce || existing.getAttribute('nonce') || '') : '';
                        if (pageNonce) {
                            s.nonce = pageNonce;
                            s.setAttribute('nonce', pageNonce);
                        }
                        const url = `https://www.google.com/recaptcha/enterprise.js?trustedtypes=true&render=${encodeURIComponent(sk)}`;
                        if (window.trustedTypes && window.trustedTypes.createPolicy) {
                            try {
                                const policyName = 'gflowRecaptcha_' + Math.random().toString(36).slice(2, 10);
                                const p = window.trustedTypes.createPolicy(policyName, { createScriptURL: u => u });
                                s.src = p.createScriptURL(url);
                            } catch (e) {
                                s.setAttribute('src', url);
                            }
                        } else {
                            s.src = url;
                        }
                        s.onload = resolve;
                        s.onerror = () => reject(new Error('Failed to load Google reCAPTCHA enterprise.js'));
                        document.head.appendChild(s);
                    });
                }""",
                {"sk": sitekey},
            )

    async def _mint_unlocked(self, page: Any, action: str) -> str | None:
        sitekey = self._sitekey or self._default_sitekey
        if not sitekey:
            logger.warning("No reCAPTCHA sitekey discovered on flow.google.com; proceeding without token")
            return None
        try:
            await page.mouse.move(random.randint(240, 960), random.randint(180, 680))
        except Exception:
            pass
        self._check_stops()
        token = await page.evaluate(
            """async ({ sitekey, action }) => {
                return await new Promise((resolve, reject) => {
                    window.grecaptcha.enterprise.ready(() => {
                        window.grecaptcha.enterprise
                            .execute(sitekey, { action })
                            .then(resolve)
                            .catch(reject);
                    });
                });
            }""",
            {"sitekey": sitekey, "action": action},
        )
        return str(token) if token else None

    async def get_token(self, action: str, *, project_id: str | None = None) -> str | None:
        """Mint a fresh Enterprise reCAPTCHA token for `action`, rebuilding once if page staled."""
        async with self._lock, ProfileLease(self._storage_state_path, purpose="session-foreground", wait_seconds=0):
            for attempt in range(2):
                try:
                    await self._pace_unlocked()
                    self._begin()
                    page = await self._ensure_page(project_id=project_id)
                    tok = await self._mint_unlocked(page, action)
                    self._check_stops()
                    self._last_mutation_ts = time.monotonic()
                    self._schedule_idle_close()
                    return tok
                except RiskChallengedError:
                    await self._close_unlocked()
                    raise
                except GFlowError:
                    await self._prefer_risk()
                    raise
                except Exception as exc:
                    await self._close_unlocked()
                    self._check_watch()  # after closing, which can deliver a last event
                    if attempt == 0:
                        await asyncio.sleep(1.0)
                        continue
                    err = RpcError(
                        f"Browser reCAPTCHA context error while minting {action}.",
                        error_code=ERR_UPSTREAM_ERROR,
                        retriable=True,
                    )
                    err.details.update({"action": action, "cause": type(exc).__name__})
                    raise err from exc
        return None

    def _check_risk_stop(self) -> None:
        if self._profile:
            check_profile(self._profile)

    def _check_stops(self) -> None:
        """Look at both signals before starting another browser step."""
        self._check_watch()
        self._check_risk_stop()

    def _begin(self) -> None:
        self._check_risk_stop()
        if self._profile and self._watch is not None:
            self._watch.reset()

    async def _prefer_risk(self, sent_rpc_id: str | None = None) -> None:
        """A block the browser saw outranks the error that followed it."""
        try:
            self._check_watch(sent_rpc_id)
        except RiskChallengedError:
            await self._close_unlocked()
            raise

    def _check_watch(self, sent_rpc_id: str | None = None) -> None:
        if self._watch is not None:
            self._watch.check(charged=_charge_risk(sent_rpc_id) if sent_rpc_id else "no")

    async def call_guarded_rpc(
        self,
        action: str,
        project_id: str,
        build_fn: Callable[[str | None], tuple[str, Any]],
        *, trace: RequestTrace | None = None,
    ) -> Any:
        """Mint an Enterprise reCAPTCHA token AND execute the Boq mutation via same-page `fetch()`.

        Executing the mutation from the exact same Chrome TLS/cookie/WIZ context that minted
        the `grecaptcha.enterprise` token avoids cross-context `PUBLIC_ERROR_UNUSUAL_ACTIVITY`
        false positives on `VIDEO_GENERATION` and `IMAGE_GENERATION`.
        """
        async with self._lock, ProfileLease(self._storage_state_path, purpose="session-foreground", wait_seconds=0):
            for attempt in range(2):
                dispatched = False
                sent_rpc_id: str | None = None
                try:
                    await self._pace_unlocked()
                    self._begin()
                    page = await self._ensure_page(project_id=project_id)
                    token = await self._token_in_slot(page, action)
                    rpc_id, payload = build_fn(token)
                    sent_rpc_id = rpc_id
                    self._req_counter += 100000

                    inner_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                    f_req = json.dumps(
                        [[[rpc_id, inner_json, None, "generic"]]],
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    qs = urllib.parse.urlencode(
                        {
                            "rpcids": rpc_id,
                            "source-path": f"/project/{project_id}",
                            "bl": self._wiz_meta.get("bl", ""),
                            "f.sid": self._wiz_meta.get("fsid", ""),
                            "hl": "en",
                            "_reqid": str(self._req_counter),
                            "rt": "c",
                        }
                    )
                    form_body = (
                        urllib.parse.urlencode(
                            {
                                "f.req": f_req,
                                "at": self._wiz_meta.get("at", ""),
                            }
                        )
                        + "&"
                    )
                    self._last_mutation_ts = time.monotonic()
                    self._check_risk_stop()
                    self._check_watch()
                    # From here a lost reply can hide a successful, billable submission.
                    guarded_write(self._profile, self._guarded_event(), upload_image=action == "UPLOAD_IMAGE")
                    dispatched = True
                    trace = trace or RequestTrace(self._profile, "browser")
                    with trace.dispatch(rpc_id):
                        resp = await page.evaluate(
                            """async ({ url, body }) => {
                                const r = await fetch(url, {
                                    method: 'POST',
                                    headers: {
                                        'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8',
                                        'X-Same-Domain': '1',
                                    },
                                    body,
                                    credentials: 'include',
                                });
                                return { status: r.status, url: r.url, text: await r.text(), retry_after: r.headers.get("Retry-After") };
                            }""",
                            {"url": f"{FLOW_BASE_URL}{BATCHEXECUTE_PATH}?{qs}", "body": form_body},
                        )
                        trace.status = resp.get("status")
                        self._schedule_idle_close()
                        self._check_watch(rpc_id)
                        with capture_risk(self._profile):
                            return _parse_mutation_response(rpc_id, resp)
                except RiskChallengedError:
                    await self._close_unlocked()  # nothing more to do here; free the browser profile
                    raise
                except GFlowError as exc:
                    await self._prefer_risk(sent_rpc_id if dispatched else None)
                    if dispatched:
                        if exc.charged == "maybe" and exc.next_action == "retry":
                            exc.retriable = False
                            exc.next_action = "reconcile"
                            exc.details.setdefault("action", action)
                            exc.details.setdefault("rpc_id", sent_rpc_id)
                        raise
                    if type(exc) is GFlowError and exc.retriable and attempt == 0:
                        await self._close_unlocked()
                        continue
                    raise
                except Exception as exc:
                    await self._close_unlocked()
                    self._check_watch(sent_rpc_id if dispatched else None)
                    if not dispatched and attempt == 0:
                        await asyncio.sleep(1.0)
                        continue
                    err = RpcError(
                        "Submission outcome unknown. Check project media before resubmitting."
                        if dispatched else f"Browser preparation failed before submission ({action}).",
                        retriable=not dispatched,
                        charged="maybe" if dispatched else "no",
                        next_action="reconcile" if dispatched else "retry",
                    )
                    err.details.update(
                        {
                            "action": action,
                            "rpc_id": sent_rpc_id,
                            "cause": type(exc).__name__,
                        }
                    )
                    raise err from exc
        raise RpcError("Unreachable call_guarded_rpc state", error_code=ERR_UPSTREAM_ERROR)

    async def close(self) -> None:
        self._cancel_idle_task()
        async with self._lock:
            await self._close_unlocked()
