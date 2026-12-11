"""Regression tests for the 2026-12-11 review fixes."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from gflow._budget import enforce_credit_cap
from gflow._lease import ProfileLease
from gflow._recaptcha import RecaptchaTokenProvider
from gflow.auth import _is_unauthenticated_flow_url
from gflow.exceptions import CreditCapExceededError, RateLimitedError, ValidationError
from gflow.mcp._ratelimit import GenerationRateLimiter


def test_lease_release_clears_holder_metadata(tmp_path: Path) -> None:
    bdir = tmp_path / "browser_profile"
    bdir.mkdir()
    lease = ProfileLease(bdir, purpose="test")
    lease.acquire()
    assert '"purpose": "test"' in lease.lock_path.read_text()
    lease.release()
    assert lease.lock_path.exists()
    assert lease.lock_path.read_text() == ""


def test_budget_fails_closed_when_price_unknown() -> None:
    with pytest.raises(CreditCapExceededError) as ei:
        enforce_credit_cap(estimated_credits=None, max_credits=50, model_key="mystery_model")
    assert ei.value.details["reason"] == "price_unknown"
    assert ei.value.charged == "no"
    # No budget set -> unknown price is fine.
    enforce_credit_cap(estimated_credits=None, max_credits=None, model_key="mystery_model")


@pytest.mark.asyncio
async def test_rate_limiter_refunds_token_on_local_fix_input_error() -> None:
    limiter = GenerationRateLimiter(capacity=1, refill_seconds=3600)
    with pytest.raises(ValidationError):
        async with limiter.guard("flow_generate_image"):
            raise ValidationError("bad prompt")
    # Token was refunded, so the next real call still passes...
    async with limiter.guard("flow_generate_image"):
        pass
    # ...and the bucket is now empty.
    with pytest.raises(RateLimitedError):
        await limiter.acquire("flow_generate_image")


@pytest.mark.asyncio
async def test_rate_limiter_keeps_token_on_upstream_error() -> None:
    from gflow.exceptions import RpcError

    limiter = GenerationRateLimiter(capacity=1, refill_seconds=3600)
    with pytest.raises(RpcError):
        async with limiter.guard("flow_generate_image"):
            raise RpcError("upstream 500", retriable=True)
    with pytest.raises(RateLimitedError):
        await limiter.acquire("flow_generate_image")


def test_unauthenticated_flow_url_detection() -> None:
    assert _is_unauthenticated_flow_url("https://flow.google.com/about?returnUrl=%2Fproject%2Fx")
    assert _is_unauthenticated_flow_url("https://accounts.google.com/ServiceLogin?x=1")
    assert not _is_unauthenticated_flow_url("https://flow.google.com/project/abc")
    assert not _is_unauthenticated_flow_url("https://flow.google.com/?pli=1")
    assert not _is_unauthenticated_flow_url("https://flow.google.com/aboutness")


class _FakeCtx:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_idle_browser_closes_and_releases_lease(tmp_path: Path) -> None:
    bdir = tmp_path / "browser_profile"
    bdir.mkdir()
    prov = RecaptchaTokenProvider(tmp_path / "storage_state.json", idle_seconds=0.2)
    lease = ProfileLease(bdir, purpose="recaptcha")
    await lease.aacquire()
    ctx: Any = _FakeCtx()
    prov._context = ctx
    prov._profile_lease = lease

    prov._schedule_idle_close()
    await asyncio.sleep(0.1)
    prov._schedule_idle_close()  # activity re-arms the deadline
    await asyncio.sleep(0.15)
    assert prov.browser_open, "should not close while recently used"
    await asyncio.sleep(0.3)
    assert ctx.closed
    assert not prov.browser_open
    assert not lease.held
    # Another lease on the same dir can now be taken.
    again = ProfileLease(bdir, purpose="cli")
    again.acquire()
    again.release()


@pytest.mark.asyncio
async def test_idle_disabled_and_close_cancels_watch(tmp_path: Path) -> None:
    prov = RecaptchaTokenProvider(tmp_path / "s.json", idle_seconds=0)
    prov._schedule_idle_close()
    assert prov._idle_handle is None

    prov2 = RecaptchaTokenProvider(tmp_path / "s.json", idle_seconds=60)
    prov2._schedule_idle_close()
    handle = prov2._idle_handle
    assert handle is not None
    await prov2.close()
    assert handle.cancelled()
    assert prov2._idle_handle is None


@pytest.mark.asyncio
async def test_idle_timer_does_not_depend_on_asyncio_sleep(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A patched no-op asyncio.sleep must not turn the idle watcher into a busy loop."""

    async def _noop_sleep(_d: float) -> None:
        return None

    monkeypatch.setattr("gflow._recaptcha.asyncio.sleep", _noop_sleep)
    prov = RecaptchaTokenProvider(tmp_path / "s.json", idle_seconds=30)
    prov._schedule_idle_close()
    await asyncio.wait_for(prov.close(), timeout=2)


def test_persistent_launch_extras_use_real_keychain_for_system_chrome() -> None:
    from gflow._recaptcha import DEFAULT_BROWSER_IDLE_SECONDS, persistent_launch_extras

    assert DEFAULT_BROWSER_IDLE_SECONDS == 0.0
    extras = persistent_launch_extras("chrome")
    assert "--use-mock-keychain" in extras["ignore_default_args"]
    assert "--password-store=basic" in extras["ignore_default_args"]
    assert persistent_launch_extras(None) == {}


def test_resolving_unknown_profile_paths_does_not_create_empty_dir(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from gflow.paths import get_context_path, get_storage_state_path, list_profiles, load_context

    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    typo_profile = "eb3e56af-82bb-49cf-80b4-e2c78f660ff6"

    assert not get_storage_state_path(typo_profile).exists()
    assert not get_context_path(typo_profile).exists()
    assert load_context(typo_profile) == {}
    assert list_profiles() == []
    assert not (tmp_path / "profiles" / typo_profile).exists()
