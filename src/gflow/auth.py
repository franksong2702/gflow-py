"""Authentication, automatic cookie rotation (`RotateCookies`), session recovery, and browser login."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import shutil
import time
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any

import httpx

from ._interstitial import BrowserWatch, response_hook
from ._lease import ProfileLease
from ._mcp_pause import check_profile
from ._session_policy import auto_recover_enabled, keepalive_enabled, request_hook
from ._stats import event
from ._recaptcha import _allow_bundled_chromium, _resolve_headless, persistent_launch_extras, require_display
from ._rpc import FLOW_BASE_URL
from .exceptions import AuthError, GFlowError, ProfileLockedError, RateLimitedError, RiskChallengedError, RpcError
from .paths import (
    _atomic_write_json,
    get_active_profile,
    get_browser_profile_dir,
    get_profile_dir,
    get_storage_state_path,
)

logger = logging.getLogger(__name__)

REQUIRED_AUTH_COOKIES = ("SID", "__Secure-1PSID")

ROTATE_COOKIES_URL = "https://accounts.google.com/RotateCookies"
_ROTATE_HEADERS = {
    "Content-Type": "application/json",
    "Origin": "https://accounts.google.com",
}
_ROTATE_BODY = '[000,"-0000000000000000000"]'

# Default proactive keepalive interval (9 minutes, inside Google's 600s `identity.hfcr` window)
DEFAULT_KEEPALIVE_INTERVAL_SECONDS = 540.0
DEFAULT_RECENT_ROTATION_DEDUP_SECONDS = 240.0
ROTATE_429_BASE_BACKOFF_SECONDS = 900.0
ROTATE_429_MAX_BACKOFF_SECONDS = 3600.0
ROTATE_AUTH_EXPIRED_BACKOFF_SECONDS = 21600.0

_ROTATE_COOLDOWN_UNTIL: dict[str, float] = {}
_ROTATE_CONSECUTIVE_429: dict[str, int] = {}
_ROTATE_AUTH_EXPIRED_STATE: dict[str, tuple[float, float]] = {}
_ROTATE_LAST_HTTP_STATUS: dict[str, int] = {}


def _storage_cooldown_key(storage_path: Path) -> str:
    try:
        return str(storage_path.expanduser().resolve())
    except OSError:
        return str(storage_path)


def _storage_mtime(storage_path: Path) -> float:
    try:
        return storage_path.stat().st_mtime if storage_path.exists() else -1.0
    except OSError:
        return -1.0


def get_auth_expired_cooldown_remaining(storage_path: Path) -> float:
    """Return remaining seconds of proactive auth-expired circuit breaker for `storage_path`.

    Automatically clears if `storage_path` mtime changed on disk (e.g. operator ran `gflow login`).
    """
    key = _storage_cooldown_key(storage_path)
    state = _ROTATE_AUTH_EXPIRED_STATE.get(key)
    if state is None:
        return 0.0
    until, recorded_mtime = state
    if _storage_mtime(storage_path) != recorded_mtime:
        _ROTATE_AUTH_EXPIRED_STATE.pop(key, None)
        return 0.0
    rem = until - time.monotonic()
    if rem <= 0.0:
        _ROTATE_AUTH_EXPIRED_STATE.pop(key, None)
        return 0.0
    return rem


def record_auth_expired_cooldown(
    storage_path: Path,
    *,
    backoff_seconds: float = ROTATE_AUTH_EXPIRED_BACKOFF_SECONDS,
) -> float:
    """Pause proactive `RotateCookies` polling after unrecoverable 401/403 until re-login or timeout."""
    key = _storage_cooldown_key(storage_path)
    _ROTATE_AUTH_EXPIRED_STATE[key] = (
        time.monotonic() + backoff_seconds,
        _storage_mtime(storage_path),
    )
    logger.warning(
        "Proactive cookie rotation failed with expired/revoked Google session (%s); "
        "pausing proactive RotateCookies for %.0fs (resumes automatically once storage_state.json is updated).",
        storage_path,
        backoff_seconds,
    )
    return backoff_seconds


def get_last_rotation_http_status(storage_path: Path) -> int | None:
    """Return the most recent HTTP status code observed from `RotateCookies` for `storage_path`."""
    return _ROTATE_LAST_HTTP_STATUS.get(_storage_cooldown_key(storage_path))


def get_rotation_cooldown_remaining(storage_path: Path) -> float:
    """Return remaining seconds of proactive `RotateCookies` backoff (HTTP 429 or dead-auth circuit breaker)."""
    rate_rem = max(0.0, _ROTATE_COOLDOWN_UNTIL.get(_storage_cooldown_key(storage_path), 0.0) - time.monotonic())
    auth_rem = get_auth_expired_cooldown_remaining(storage_path)
    return max(rate_rem, auth_rem)


def clear_rotation_cooldown(storage_path: Path | None = None) -> None:
    """Reset in-memory rotation backoff state (for tests or after fresh login)."""
    if storage_path is None:
        _ROTATE_COOLDOWN_UNTIL.clear()
        _ROTATE_CONSECUTIVE_429.clear()
        _ROTATE_AUTH_EXPIRED_STATE.clear()
        _ROTATE_LAST_HTTP_STATUS.clear()
        return
    key = _storage_cooldown_key(storage_path)
    _ROTATE_COOLDOWN_UNTIL.pop(key, None)
    _ROTATE_CONSECUTIVE_429.pop(key, None)
    _ROTATE_AUTH_EXPIRED_STATE.pop(key, None)
    _ROTATE_LAST_HTTP_STATUS.pop(key, None)


def load_cookies_from_storage(storage_path: Path) -> httpx.Cookies:
    """Load `.google.com` & `flow.google.com` cookies from a Playwright `storage_state.json`."""
    if not storage_path.exists():
        raise AuthError(
            f"Authentication file not found at {storage_path}. "
            "Run 'gflow login' (or 'gflow login --from-notebooklm') to authenticate."
        )
    try:
        raw = json.loads(storage_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AuthError(f"Failed to parse storage_state.json at {storage_path}: {exc}") from exc

    cookie_list = raw.get("cookies") if isinstance(raw, dict) else None
    if not isinstance(cookie_list, list):
        raise AuthError(
            f"Invalid storage_state.json format at {storage_path}: missing 'cookies' list."
        )

    jar = httpx.Cookies()
    found_names: set[str] = set()
    for entry in cookie_list:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        value = entry.get("value")
        domain = entry.get("domain", "")
        path = entry.get("path", "/")
        if not isinstance(name, str) or not isinstance(value, str):
            continue
        if "google" in domain:
            jar.set(name, value, domain=domain, path=path)
            found_names.add(name)

    missing = [c for c in REQUIRED_AUTH_COOKIES if c not in found_names]
    if missing:
        raise AuthError(
            f"Missing required Google session cookies ({', '.join(missing)}) in {storage_path}. "
            "Run 'gflow login' to re-authenticate."
        )
    return jar


def _merge_jar_into_storage_file(storage_path: Path, jar: httpx.Cookies) -> None:
    """Persist rotated cookies from ``jar`` back into Playwright ``storage_state.json`` atomically."""
    try:
        data = json.loads(storage_path.read_text(encoding="utf-8")) if storage_path.exists() else {}
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    existing = data.get("cookies")
    if not isinstance(existing, list):
        existing = []

    by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    order: list[tuple[str, str, str]] = []
    for row in existing:
        if not isinstance(row, dict):
            continue
        k = (
            str(row.get("name") or ""),
            str(row.get("domain") or ""),
            str(row.get("path") or "/"),
        )
        if k[0]:
            if k not in by_key:
                order.append(k)
            by_key[k] = dict(row)

    for c in jar.jar:
        if not c.name or c.value is None:
            continue
        domain = c.domain or ".google.com"
        path = c.path or "/"
        k = (c.name, domain, path)
        prev = by_key.get(k, {})
        same_site = prev.get("sameSite", "None")
        if same_site not in ("Strict", "Lax", "None"):
            same_site = "Lax"
        is_secure = bool(
            c.secure
            or prev.get("secure", False)
            or c.name.startswith(("__Secure-", "__Host-"))
            or same_site == "None"
        )
        if c.name.startswith("__Host-"):
            domain = domain.lstrip(".")
            path = "/"
        updated: dict[str, Any] = {
            **prev,
            "name": c.name,
            "value": c.value,
            "domain": domain,
            "path": path,
            "expires": float(c.expires) if c.expires else prev.get("expires", -1),
            "httpOnly": prev.get("httpOnly", True),
            "secure": is_secure,
            "sameSite": same_site,
        }
        if k not in by_key:
            order.append(k)
        by_key[k] = updated

    data["cookies"] = [by_key[k] for k in order]
    if "origins" not in data:
        data["origins"] = []
    _atomic_write_json(storage_path, data, mode=0o600)


def _session_version(path: Path) -> tuple[int, int, int, int] | None:
    try:
        stat = path.stat()
        return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size
    except FileNotFoundError:
        return None


async def rotate_google_cookies(
    storage_path: Path,
    *,
    profile: str | None = None,
    source_jar: httpx.Cookies | None = None,
    min_fresh_age_seconds: float = 0.0,
    respect_cooldown: bool = False,
) -> httpx.Cookies | None:
    """Call ``accounts.google.com/RotateCookies`` to refresh ``__Secure-1PSIDTS`` & ``SIDCC``.

    On HTTP 200, persists rotated cookies to ``storage_path`` (`0600`) and returns the fresh jar.
    When ``min_fresh_age_seconds > 0`` and ``storage_path`` was recently updated on disk (e.g. by
    a sibling ``gflow`` or ``notebooklm`` process), reuses the fresh on-disk jar without an extra POST.
    On HTTP 429, records exponential backoff so proactive keepalive loops stop hammering Google.
    """
    if not keepalive_enabled():
        return None
    profile = get_active_profile(profile)  # a risk stop always needs somewhere to be saved
    cooldown_key = _storage_cooldown_key(storage_path)
    if respect_cooldown and get_rotation_cooldown_remaining(storage_path) > 0.0:
        return None

    if min_fresh_age_seconds > 0.0 and source_jar is None and storage_path.exists():
        try:
            age = time.time() - storage_path.stat().st_mtime
            if 0.0 <= age < min_fresh_age_seconds:
                return load_cookies_from_storage(storage_path)
        except (OSError, AuthError):
            pass

    try:
        version = _session_version(storage_path)
        base_jar = source_jar if source_jar is not None else load_cookies_from_storage(storage_path)
    except AuthError:
        return None

    # Clone jar into an isolated client so failed rotation does not mutate caller state
    fresh_jar = httpx.Cookies()
    for c in base_jar.jar:
        if c.name and c.value is not None:
            fresh_jar.set(c.name, c.value, domain=c.domain or "", path=c.path or "/")

    try:
        async with httpx.AsyncClient(
            cookies=fresh_jar,
            event_hooks={"request": [request_hook(profile, "rotate")], "response": [response_hook(lambda: profile)]},
            follow_redirects=True,
            timeout=12.0,
        ) as client:
            resp = await client.post(
                ROTATE_COOKIES_URL,
                headers=_ROTATE_HEADERS,
                content=_ROTATE_BODY,
            )
            _ROTATE_LAST_HTTP_STATUS[cooldown_key] = resp.status_code
            if resp.status_code == 429:
                strikes = _ROTATE_CONSECUTIVE_429.get(cooldown_key, 0) + 1
                _ROTATE_CONSECUTIVE_429[cooldown_key] = strikes
                retry_after_hdr = (resp.headers.get("Retry-After") or "").strip()
                backoff = (
                    float(retry_after_hdr)
                    if retry_after_hdr.isdigit() and int(retry_after_hdr) > 0
                    else min(
                        ROTATE_429_MAX_BACKOFF_SECONDS,
                        ROTATE_429_BASE_BACKOFF_SECONDS * (2 ** (strikes - 1)),
                    )
                    + random.uniform(5.0, 30.0)
                )
                _ROTATE_COOLDOWN_UNTIL[cooldown_key] = time.monotonic() + backoff
                logger.warning(
                    "Google RotateCookies returned HTTP 429 (strike %d); backing off proactive rotation for %.0fs.",
                    strikes,
                    backoff,
                )
                return None
            if resp.status_code != 200:
                return None
            _ROTATE_CONSECUTIVE_429.pop(cooldown_key, None)
            _ROTATE_COOLDOWN_UNTIL.pop(cooldown_key, None)
            _ROTATE_AUTH_EXPIRED_STATE.pop(cooldown_key, None)
            # Non-cooperating writers (e.g. a separate login tool) may have replaced it.
            if _session_version(storage_path) != version:
                return load_cookies_from_storage(storage_path)
            rotated_jar = client.cookies
            _merge_jar_into_storage_file(storage_path, rotated_jar)
            event(profile, "session_rotate")
            return load_cookies_from_storage(storage_path)
    except RiskChallengedError:
        raise
    except Exception as exc:
        logger.debug("RotateCookies attempt failed: %s", exc)
        return None


async def _verify_jar_against_flow(jar: httpx.Cookies, profile: str) -> bool:
    """Quick check whether ``jar`` loads ``flow.google.com`` with a live ``SNlM0e`` XSRF token."""
    try:
        async with httpx.AsyncClient(
            cookies=jar,
            event_hooks={"request": [request_hook(profile, "verify")], "response": [response_hook(lambda: profile)]},
            follow_redirects=True,
            timeout=12.0,
        ) as client:
            resp = await client.get(f"{FLOW_BASE_URL}/?pli=1")
            if resp.status_code == 429:
                raise RateLimitedError.from_http("session verification", resp.headers.get("Retry-After"))
            if resp.status_code >= 500:
                raise RpcError("Flow session verification unavailable", code=resp.status_code)
            url = str(resp.url)
            if "accounts.google.com" in url or "ServiceLogin" in url:
                return False
            verified = '"SNlM0e":"' in resp.text
            if verified:
                event(profile, "session_verified")
            return verified
    except httpx.HTTPError as exc:
        raise RpcError("Flow session verification unavailable") from exc


def _is_unauthenticated_flow_url(url: str) -> bool:
    """True for Google sign-in pages or Flow's logged-out ``/about`` landing page."""
    if "accounts.google.com" in url or "ServiceLogin" in url:
        return True
    path = urlsplit(url).path.rstrip("/")
    return path == "/about" or path.startswith("/about/")


async def _read_browser_session(context: Any, dest_storage: Path, profile: str) -> httpx.Cookies | None:
    page = context.pages[0] if context.pages else await context.new_page()
    event(profile, "request_browser_verify")
    watch = BrowserWatch(context, profile)
    await watch.goto(page, f"{FLOW_BASE_URL}/?pli=1", wait_until="domcontentloaded", timeout=20000)
    with watch.guard():
        if _is_unauthenticated_flow_url(page.url):
            return None
        for _ in range(15):
            snlm0e = await page.evaluate(
                "() => (window.WIZ_global_data && window.WIZ_global_data.SNlM0e) || null"
            )
            if snlm0e:
                await asyncio.sleep(0.8)
                dest_storage.parent.mkdir(parents=True, exist_ok=True)
                watch.check()
                await context.storage_state(path=str(dest_storage))
                try:
                    os.chmod(dest_storage, 0o600)
                except OSError:
                    pass
                jar = load_cookies_from_storage(dest_storage)
                # Do NOT RotateCookies here: an extra HTTP-side rotation immediately
                # diverges storage_state.json from the browser_profile's native cookies.
                return jar
            await asyncio.sleep(0.4)
        return None


async def _open_recovery_context(p: Any, browser_dir: Path, profile: str) -> Any:
    channels: tuple[str | None, ...] = ("chrome", None) if _allow_bundled_chromium() else ("chrome",)
    context = None
    for ch in channels:
        try:
            launch_kwargs: dict[str, Any] = {
                "user_data_dir": str(browser_dir),
                "headless": False,
                "args": ["--disable-blink-features=AutomationControlled"],
            }
            if ch is not None:
                launch_kwargs["channel"] = ch
            launch_kwargs.update(persistent_launch_extras(ch))
            context = await p.chromium.launch_persistent_context(**launch_kwargs)
            event(profile, "recovery_browser_headed")
            break
        except Exception:
            context = None
    return context


async def _remint_from_browser_profile(
    browser_dir: Path,
    dest_storage: Path,
    profile: str,
) -> httpx.Cookies | None:
    """Restore a session with a visible browser from a persistent Chromium profile directory."""
    if not browser_dir.is_dir():
        return None
    # Check if profile actually has Cookies sqlite DB (i.e. was logged into before)
    has_cookies_db = (browser_dir / "Default" / "Cookies").exists() or (browser_dir / "Cookies").exists()
    if not has_cookies_db:
        return None
    check_profile(profile)
    require_display()
    _resolve_headless(None)
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return None

    try:
        async with ProfileLease(browser_dir, purpose="headed-remint"):
            async with async_playwright() as p:
                context = await _open_recovery_context(p, browser_dir, profile)
                if context is None:
                    return None
                try:
                    return await _read_browser_session(context, dest_storage, profile)
                finally:
                    await context.close()
    except ProfileLockedError as exc:
        logger.debug("Headed browser_profile re-mint skipped (profile locked): %s", exc)
        return None
    except RiskChallengedError:
        raise
    except Exception as exc:
        logger.debug("Headed browser_profile re-mint skipped/failed (%s): %s", browser_dir, exc)
        return None


def _check_rotation_limit(path: Path) -> None:
    remaining = get_rotation_cooldown_remaining(path)
    if remaining > 0:
        raise RateLimitedError.from_http("RotateCookies", str(int(remaining) + 1))


async def recover_google_session(
    *,
    profile: str,
    storage_path: Path,
) -> httpx.Cookies:
    """Multi-rung automatic Google session renewal (L1/L2/L3).

    Raises :class:`AuthError` (`error_code="AUTH_EXPIRED"`) immediately if all rungs fail.
    """
    check_profile(profile)
    relogin_cmd = "gflow login" if profile == "default" else f"gflow --profile {profile} login"
    if not auto_recover_enabled():
        raise AuthError(
            f"AUTH_EXPIRED: Google Flow session for profile '{profile}' has expired "
            f"(auto-renew disabled). Run '{relogin_cmd}' on the server host.",
            details={"profile": profile, "relogin_command": relogin_cmd},
        )

    _check_rotation_limit(storage_path)
    # Rung 0: Reload storage_path from disk in case another process already rotated it
    if storage_path.exists():
        try:
            disk_jar = load_cookies_from_storage(storage_path)
            if await _verify_jar_against_flow(disk_jar, profile):
                event(profile, "recovery_disk")
                return disk_jar
        except AuthError:
            pass

        # Rung 1: Direct RotateCookies POST against storage_path
        rotated = None
        if keepalive_enabled():
            rotated = await rotate_google_cookies(storage_path, profile=profile, respect_cooldown=True)
        _check_rotation_limit(storage_path)
        if rotated is not None and await _verify_jar_against_flow(rotated, profile):
            event(profile, "recovery_rotation")
            logger.info("Recovered Google Flow session via RotateCookies (Rung 1).")
            return rotated

    # Rung 2: Sync from active co-located ~/.notebooklm profile if present & valid
    if os.environ.get("GFLOW_DISABLE_SIBLING_AUTH_SYNC") != "1":
        sibling_candidates = [
            Path.home() / ".notebooklm" / "profiles" / profile / "storage_state.json",
        ]
        if profile == "default":
            sibling_candidates.append(
                Path.home() / ".notebooklm" / "profiles" / "default" / "storage_state.json"
            )
        for candidate in sibling_candidates:
            if candidate.exists() and candidate.resolve() != storage_path.resolve():
                try:
                    sib_jar = load_cookies_from_storage(candidate)
                    if await _verify_jar_against_flow(sib_jar, profile):
                        shutil.copyfile(candidate, storage_path)
                        try:
                            os.chmod(storage_path, 0o600)
                        except OSError:
                            pass
                        event(profile, "recovery_sibling")
                        logger.info("Recovered Google Flow session from active sibling profile %s (Rung 2).", candidate)
                        return sib_jar
                except (AuthError, OSError):
                    continue

    # Rung 3: Visible browser session recovery
    if os.environ.get("GFLOW_DISABLE_HEADLESS_REAUTH") != "1":
        candidate_dirs = [
            get_profile_dir(profile, create=False) / "browser_profile",
            Path.home() / ".notebooklm" / "profiles" / profile / "browser_profile",
        ]
        if profile == "default":
            candidate_dirs.append(
                Path.home() / ".notebooklm" / "profiles" / "default" / "browser_profile"
            )
        for bdir in candidate_dirs:
            reminted = await _remint_from_browser_profile(bdir, storage_path, profile)
            if reminted is not None and await _verify_jar_against_flow(reminted, profile):
                event(profile, "recovery_browser")
                logger.info("Recovered Google Flow session via headed browser_profile %s (Rung 3).", bdir)
                return reminted

    raise AuthError(
        f"AUTH_EXPIRED: Google Flow login session for profile '{profile}' has expired and "
        "automatic renewal (RotateCookies + sibling sync + headed browser_profile re-mint) "
        f"could not recover it. Please notify the operator to run '{relogin_cmd}' on the server host.",
        details={"profile": profile, "relogin_command": relogin_cmd},
    )


def import_storage_state(
    source_path: str | Path,
    *,
    profile: str | None = None,
) -> Path:
    """Import an existing Playwright `storage_state.json` (e.g. from `~/.notebooklm`)."""
    src = Path(source_path).expanduser()
    load_cookies_from_storage(src)
    dest = get_storage_state_path(profile)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with ProfileLease(dest, purpose="session-import"):
        shutil.copyfile(src, dest)
        event(get_active_profile(profile), "session_import")
    try:
        os.chmod(dest, 0o600)
    except OSError:
        pass
    return dest


def find_notebooklm_storage_state(profile: str = "default") -> Path:
    candidates = [
        Path.home() / ".notebooklm" / "profiles" / profile / "storage_state.json",
        Path.home() / ".notebooklm" / "storage_state.json",
    ]
    for c in candidates:
        if c.exists():
            return c
    raise AuthError(
        "No NotebookLM storage_state.json found under ~/.notebooklm/. "
        "Run 'gflow login' to sign in via browser."
    )


async def login_via_browser(
    *,
    profile: str | None = None,
    browser_channel: str = "auto",
    timeout_seconds: int = 300,
    fresh: bool = False,
    storage_override: Path | None = None,
) -> Path:
    """Launch an interactive browser window for Google Flow sign-in and save `storage_state.json`.

    When ``browser_channel="auto"`` (default), prefers the system Google Chrome
    (``channel="chrome"``) so OS Passkeys / Touch ID / password managers work,
    and automatically falls back to Playwright's bundled Chromium if Chrome is
    not installed.
    """
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise GFlowError(
            "Playwright is not installed. Run: pip install 'gflow-py[browser]' && playwright install chromium",
            retriable=False,
        ) from exc

    require_display()
    _resolve_headless(None)
    resolved_profile = get_active_profile(profile)
    check_profile(resolved_profile)
    browser_dir = get_browser_profile_dir(resolved_profile)
    dest = storage_override or get_storage_state_path(resolved_profile)
    dest.parent.mkdir(parents=True, exist_ok=True)

    channels_to_try: list[str | None]
    if browser_channel == "auto":
        channels_to_try = ["chrome", None]
    elif browser_channel == "chromium":
        channels_to_try = [None]
    else:
        channels_to_try = [browser_channel]

    async with ProfileLease(dest, purpose="session-login"), ProfileLease(browser_dir, purpose="login"):
        if fresh and browser_dir.exists():
            shutil.rmtree(browser_dir)
            browser_dir.mkdir(parents=True, exist_ok=True)

        async with async_playwright() as p:
            context = None
            for idx, ch in enumerate(channels_to_try):
                try:
                    launch_kwargs: dict[str, Any] = {
                        "user_data_dir": str(browser_dir),
                        "channel": ch,
                        "headless": False,
                        "viewport": {"width": 1360, "height": 900},
                        "args": ["--disable-blink-features=AutomationControlled"],
                    }
                    launch_kwargs.update(persistent_launch_extras(ch))
                    context = await p.chromium.launch_persistent_context(**launch_kwargs)
                    event(resolved_profile, "login_browser_headed")
                    break
                except Exception as exc:
                    if idx + 1 < len(channels_to_try):
                        logger.info(
                            "Browser channel %r unavailable (%s); falling back to bundled Chromium.",
                            ch,
                            exc,
                        )
                        continue
                    raise
            assert context is not None  # pragma: no cover
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                watch = BrowserWatch(context, resolved_profile)
                try:
                    event(resolved_profile, "request_browser_login")
                    await watch.goto(page, f"{FLOW_BASE_URL}/", wait_until="domcontentloaded", timeout=60_000)
                except RiskChallengedError:
                    raise
                except Exception as nav_exc:
                    raise GFlowError(
                        f"Timed out or failed opening {FLOW_BASE_URL}/ in browser: {nav_exc}. "
                        "Check network/proxy connectivity or retry with '--fresh'.",
                        retriable=True,
                    ) from nav_exc

                deadline = time.monotonic() + timeout_seconds
                authenticated = False
                while time.monotonic() < deadline:
                    watch.check()
                    for pg in context.pages:
                        if pg.is_closed():
                            continue
                        url = pg.url
                        if url.startswith(FLOW_BASE_URL) and "accounts.google.com" not in url:
                            try:
                                snlm0e = await pg.evaluate(
                                    "() => (window.WIZ_global_data && window.WIZ_global_data.SNlM0e) || null"
                                )
                                if snlm0e:
                                    authenticated = True
                                    break
                            except Exception:
                                pass
                    if authenticated:
                        await asyncio.sleep(1.5)
                        watch.check()
                        await context.storage_state(path=str(dest))
                        event(resolved_profile, "session_login")
                        try:
                            os.chmod(dest, 0o600)
                        except OSError:
                            pass
                        return dest
                    await asyncio.sleep(1.0)

                raise AuthError(
                    f"Timed out waiting {timeout_seconds}s for Google Flow login in browser."
                )
            finally:
                await context.close()


def doctor_check(profile: str | None = None, explicit_storage: str | Path | None = None) -> dict[str, Any]:
    """Inspect local profile configuration, storage_state cookies, and Playwright readiness."""
    prof = get_active_profile(profile)
    prof_dir = get_profile_dir(prof, create=False)
    storage_path = get_storage_state_path(prof, explicit_storage=explicit_storage)

    cookies_ok = False
    cookie_error = None
    cookie_count = 0
    if storage_path.exists():
        try:
            jar = load_cookies_from_storage(storage_path)
            cookie_count = len(jar)
            cookies_ok = True
        except Exception as exc:
            cookie_error = str(exc)

    playwright_installed = False
    try:
        import playwright  # noqa: F401

        playwright_installed = True
    except ImportError:
        pass

    return {
        "active_profile": prof,
        "profile_dir": str(prof_dir),
        "storage_state_path": str(storage_path),
        "storage_exists": storage_path.exists(),
        "cookies_valid": cookies_ok,
        "cookie_count": cookie_count,
        "cookie_error": cookie_error,
        "playwright_installed": playwright_installed,
    }
