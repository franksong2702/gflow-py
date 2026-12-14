"""High-level async `FlowClient` SDK for Google Flow (`flow.google.com`).

The methods live in per-area mixins under ``gflow._client`` (account, projects, media,
image, video, scene); this module assembles them and keeps the construction, session
recovery and lifecycle code.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx

from ._mcp_pause import check_profile
from ._recaptcha import RecaptchaTokenProvider, _resolve_headless
from ._rpc import FlowHttpRpc
from .auth import (
    DEFAULT_RECENT_ROTATION_DEDUP_SECONDS,
    clear_rotation_cooldown,
    get_auth_expired_cooldown_remaining,
    get_last_rotation_http_status,
    load_cookies_from_storage,
    record_auth_expired_cooldown,
    recover_google_session,
    rotate_google_cookies,
)
from ._lease import ProfileLease
from .exceptions import (
    ProfileLockedError,
    AuthError,
)
from ._session_policy import auto_recover_enabled, keepalive_enabled
from ._stats import event
from .paths import get_active_profile, get_storage_state_path
from .types import (
    ModelVariant,
)

from ._client.account import _AccountMixin
from ._client.projects import _ProjectsMixin
from ._client.media import _MediaMixin
from ._client.image import _ImageMixin
from ._client.video import _VideoMixin
from ._client.scene import _SceneMixin
from ._client._base import (  # noqa: F401  (re-exported: public constants)
    ALLOWED_VIDEO_MIMES,
    MAX_EDIT_VIDEO_SECONDS,
    MAX_VIDEO_UPLOAD_BYTES,
    MIN_EDIT_VIDEO_SECONDS,
)


class FlowClient(_AccountMixin, _ProjectsMixin, _MediaMixin, _ImageMixin, _VideoMixin, _SceneMixin):
    """Async client for Google Flow projects, Veo/Omni video, Nano Banana images, and Scene Builder."""

    def __init__(
        self,
        rpc: FlowHttpRpc,
        *,
        storage_state_path: Path,
        profile: str = "default",
        headless_recaptcha: bool | None = None,
        min_mutation_interval: float | None = None,
        browser_profile_dir: Path | None = None,
        browser_engine: str | None = None,
    ) -> None:
        self._rpc = rpc
        self._storage_state_path = storage_state_path
        self._stats_source = "sdk"
        self._profile = profile
        self._recaptcha = RecaptchaTokenProvider(
            storage_state_path,
            headless=headless_recaptcha,
            profile=profile,
            min_mutation_interval=min_mutation_interval,
            browser_profile_dir=browser_profile_dir,
            browser_engine=browser_engine,
        )
        self._recovery_lock = asyncio.Lock()
        self._rpc._profile = profile
        self._rpc._on_auth_expired = self._recover_session
        self._scene_meta_cache: dict[str, tuple[str, str]] = {}
        self._cached_model_keys: dict[str, set[str]] | None = None
        self._cached_models: list[ModelVariant] | None = None
        self._cached_service_tier: int | None = None
        self._cached_paygate_tier: int | None = None

    async def _recover_session(self) -> httpx.Cookies:
        if not auto_recover_enabled():
            raise AuthError("Automatic session recovery is disabled. Run gflow login.")
        async with self._recovery_lock, ProfileLease(self._storage_state_path, purpose="session-recovery", wait_seconds=0):
            check_profile(self._profile)
            # Release our own warm browser (and its browser_profile lease) first so the
            # Rung-3 browser_profile re-mint is not silently skipped as a same-process conflict.
            await self._recaptcha.reset()
            jar = await recover_google_session(
                profile=self._profile,
                storage_path=self._storage_state_path,
            )
            await self._recaptcha.reset()
            event(self._profile, "session_recovered")
            return jar

    async def keepalive_rotate(
        self,
        *,
        min_fresh_age_seconds: float = DEFAULT_RECENT_ROTATION_DEDUP_SECONDS,
    ) -> bool:
        """Proactively rotate Google `__Secure-1PSIDTS` / `SIDCC` cookies and persist to disk.

        If `RotateCookies` rejects with HTTP 401/403, attempts a single silent session recovery
        (sibling sync / persistent `browser_profile` SSO re-mint); if recovery also fails, trips
        a circuit-breaker backoff so background keepalive stops hammering Google until re-login.
        """
        if not keepalive_enabled():
            return False
        try:
            async with ProfileLease(self._storage_state_path, purpose="session-keepalive", wait_seconds=0):
                return await self._rotate_locked(min_fresh_age_seconds)
        except ProfileLockedError:
            event(self._profile, "keepalive_deferred")
            return False

    async def _rotate_locked(self, min_fresh_age_seconds: float) -> bool:
        async with self._recovery_lock:
            check_profile(self._profile)
            if get_auth_expired_cooldown_remaining(self._storage_state_path) > 0.0:
                return False
            rotated = await rotate_google_cookies(
                self._storage_state_path,
                profile=self._profile,
                min_fresh_age_seconds=min_fresh_age_seconds,
                respect_cooldown=True,
            )
            if rotated is not None:
                await self._rpc.replace_cookies(rotated)
                return True
            if get_last_rotation_http_status(self._storage_state_path) in (401, 403):
                if not auto_recover_enabled():
                    record_auth_expired_cooldown(self._storage_state_path)
                    raise AuthError("Session expired. Run gflow login.")
                await self._recaptcha.reset()
                try:
                    recovered = await recover_google_session(
                        profile=self._profile,
                        storage_path=self._storage_state_path,
                    )
                except AuthError:
                    record_auth_expired_cooldown(self._storage_state_path)
                    return False
                event(self._profile, "keepalive_recovered")
                clear_rotation_cooldown(self._storage_state_path)
                await self._rpc.replace_cookies(recovered)
                await self._recaptcha.reset()
                return True
            return False

    @classmethod
    def from_storage(
        cls,
        *,
        profile: str | None = None,
        storage_path: str | Path | None = None,
        timeout: float = 45.0,
        min_mutation_interval: float | None = None,
        headless_recaptcha: bool | None = None,
        browser_engine: str | None = None,
    ) -> FlowClient:
        _resolve_headless(headless_recaptcha)
        resolved_profile = get_active_profile(profile)
        check_profile(resolved_profile)
        path = get_storage_state_path(resolved_profile, explicit_storage=storage_path)
        try:
            cookies = load_cookies_from_storage(path)
        except AuthError:
            if not auto_recover_enabled():
                raise
            cookies = httpx.Cookies()
        rpc = FlowHttpRpc(cookies, timeout=timeout)
        return cls(
            rpc,
            storage_state_path=path,
            profile=resolved_profile,
            headless_recaptcha=headless_recaptcha,
            min_mutation_interval=min_mutation_interval,
            browser_engine=browser_engine,
        )

    async def __aenter__(self) -> FlowClient:
        try:
            check_profile(self._profile)
            await self._rpc.bootstrap()
        except BaseException:
            await self.close()
            raise
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def close(self) -> None:
        await self._recaptcha.close()
        await self._rpc.close()
