"""Tests for P0 hardening: ProfileLease, no silent Chromium downgrade, MCP rate limit, and max_credits."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastmcp.exceptions import ToolError

from gflow._budget import (
    MAX_CREDITS_ENV,
    enforce_credit_cap,
    estimate_credits_from_catalog,
    resolve_max_credits,
)
from gflow._lease import LEASE_WAIT_ENV, ProfileLease, lock_file_for_profile
from gflow._recaptcha import ALLOW_BUNDLED_CHROMIUM_ENV, RecaptchaTokenProvider
from gflow.client import FlowClient
from gflow.exceptions import (
    ERR_INVALID_INPUT,
    ERR_RATE_LIMITED,
    CreditCapExceededError,
    GFlowError,
    ProfileLockedError,
    RateLimitedError,
    ValidationError,
)
from gflow.mcp._ratelimit import (
    RATE_LIMIT_CAPACITY_ENV,
    RATE_LIMIT_REFILL_ENV,
    GenerationRateLimiter,
)
from gflow.mcp.server import create_server
from gflow.types import MediaItem, ModelVariant


# ── P0-1: Cross-process ProfileLease ──────────────────────────────────────────


def test_profile_lease_same_process_fails_fast_and_never_unlinks(tmp_path: Path) -> None:
    profile_dir = tmp_path / "browser_profile"
    profile_dir.mkdir()
    lock_path = lock_file_for_profile(profile_dir)

    lease1 = ProfileLease(profile_dir, purpose="mcp-test")
    lease1.acquire()
    try:
        assert lease1.held
        assert lock_path.exists()

        # Same-process contention must fail fast even if wait_seconds > 0 (prevents deadlock)
        lease2 = ProfileLease(profile_dir, purpose="cli-test", wait_seconds=5.0)
        with pytest.raises(ProfileLockedError) as exc_info:
            lease2.acquire()
        err = exc_info.value
        assert err.error_code == ERR_RATE_LIMITED
        assert err.retriable is True
        assert err.charged == "no"
        assert err.next_action == "retry_after"
        assert err.details["same_process"] is True
    finally:
        lease1.release()

    # Lock file is kept on disk (never unlinked) to avoid inode races
    assert lock_path.exists()
    with ProfileLease(profile_dir, purpose="reacquire") as lease3:
        assert lease3.held


@pytest.mark.asyncio
async def test_profile_lease_cross_process_contention_and_bounded_wait(tmp_path: Path) -> None:
    profile_dir = tmp_path / "browser_profile"
    profile_dir.mkdir()
    ready_file = tmp_path / "ready"

    child_code = f"""
import pathlib, time
from gflow._lease import ProfileLease
with ProfileLease(pathlib.Path({str(profile_dir)!r}), purpose="child-holder"):
    pathlib.Path({str(ready_file)!r}).write_text("ok")
    time.sleep(0.8)
"""
    proc = subprocess.Popen([sys.executable, "-c", child_code])
    try:
        for _ in range(100):
            if ready_file.exists():
                break
            await asyncio.sleep(0.05)
        assert ready_file.exists(), "child process did not acquire lease in time"

        # Default fail-fast raises ProfileLockedError naming the child PID
        with pytest.raises(ProfileLockedError) as exc_info:
            await ProfileLease(profile_dir, purpose="parent-fast").aacquire()
        assert exc_info.value.details["same_process"] is False
        assert exc_info.value.details["holder"].get("pid") == proc.pid

        # Bounded wait acquires as soon as the child releases
        lease = ProfileLease(profile_dir, purpose="parent-wait", wait_seconds=5.0)
        await lease.aacquire()
        try:
            assert lease.held
        finally:
            lease.release()
    finally:
        proc.wait(timeout=10)


# ── P0-1b: Refuse silent downgrade to bundled Chromium ────────────────────────


@pytest.mark.asyncio
async def test_recaptcha_refuses_silent_chromium_downgrade_and_releases_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DISPLAY", ":test")
    monkeypatch.delenv(ALLOW_BUNDLED_CHROMIUM_ENV, raising=False)
    monkeypatch.delenv(LEASE_WAIT_ENV, raising=False)
    storage = tmp_path / "storage_state.json"
    storage.write_text(json.dumps({"cookies": [], "origins": []}), encoding="utf-8")
    profile_dir = tmp_path / "browser_profile"
    profile_dir.mkdir()

    seen_channels: list[str | None] = []

    class FakeChromium:
        async def launch_persistent_context(self, **kwargs: Any) -> Any:
            seen_channels.append(kwargs.get("channel"))
            raise RuntimeError("Chrome executable not found")

        async def launch(self, **kwargs: Any) -> Any:
            seen_channels.append(kwargs.get("channel"))
            raise RuntimeError("Should never fall back to ephemeral launch")

    class FakePW:
        chromium = FakeChromium()

        async def stop(self) -> None:
            return None

    class FakeStarter:
        async def start(self) -> FakePW:
            return FakePW()

    import playwright.async_api as pw_api

    monkeypatch.setattr(pw_api, "async_playwright", lambda: FakeStarter())

    provider = RecaptchaTokenProvider(storage, browser_profile_dir=profile_dir)
    with pytest.raises(GFlowError) as exc_info:
        await provider._ensure_page()

    assert seen_channels == ["chrome"]
    assert exc_info.value.retriable is False
    assert exc_info.value.charged == "no"
    assert exc_info.value.next_action == "fix_input"

    # Lease must have been released on failure so subsequent callers aren't deadlocked
    with ProfileLease(profile_dir, purpose="after-fail") as lease:
        assert lease.held


@pytest.mark.asyncio
async def test_recaptcha_allows_bundled_chromium_only_with_explicit_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DISPLAY", ":test")
    monkeypatch.setenv(ALLOW_BUNDLED_CHROMIUM_ENV, "1")
    storage = tmp_path / "storage_state.json"
    storage.write_text(json.dumps({"cookies": [], "origins": []}), encoding="utf-8")
    profile_dir = tmp_path / "browser_profile"
    profile_dir.mkdir()

    seen_channels: list[str | None] = []

    class FakePage:
        url = "https://flow.google.com/project/p1"

        def is_closed(self) -> bool:
            return False

        async def goto(self, *args: Any, **kwargs: Any) -> None:
            return None

        async def evaluate(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {"ok": True, "sk": "sitekey", "at": "at_val", "fsid": "1", "bl": "bl_val"}

    class FakeContext:
        def on(self, *args: Any) -> None:
            pass

        pages = [FakePage()]
        add_cookies_called = False

        async def add_cookies(self, cookies: Any) -> None:
            self.add_cookies_called = True

        async def add_init_script(self, script: str) -> None:
            return None

        async def close(self) -> None:
            return None

    fake_ctx = FakeContext()

    class FakeChromium:
        async def launch_persistent_context(self, **kwargs: Any) -> Any:
            ch = kwargs.get("channel")
            seen_channels.append(ch)
            if ch == "chrome":
                raise RuntimeError("No system Chrome")
            return fake_ctx

    class FakePW:
        chromium = FakeChromium()

        async def stop(self) -> None:
            return None

    class FakeStarter:
        async def start(self) -> FakePW:
            return FakePW()

    import playwright.async_api as pw_api

    monkeypatch.setattr(pw_api, "async_playwright", lambda: FakeStarter())

    provider = RecaptchaTokenProvider(storage, browser_profile_dir=profile_dir)
    try:
        page = await provider._ensure_page("p1")
        assert page is not None
        assert seen_channels == ["chrome", None]
        assert fake_ctx.add_cookies_called is False
    finally:
        await provider.close()


def test_recaptcha_injection_copies_page_csp_nonce() -> None:
    import inspect
    from gflow._recaptcha import RecaptchaTokenProvider

    src = inspect.getsource(RecaptchaTokenProvider._navigate_and_wait_gre)
    assert "script[nonce]" in src
    assert "setAttribute('nonce'" in src


def test_recaptcha_unauthenticated_url_catches_about_redirect() -> None:
    assert RecaptchaTokenProvider._is_unauthenticated_url("https://flow.google.com/about?returnUrl=%2Fproject%2Fabc")
    assert RecaptchaTokenProvider._is_unauthenticated_url("https://accounts.google.com/ServiceLogin")
    assert not RecaptchaTokenProvider._is_unauthenticated_url("https://flow.google.com/project/abc")
    assert not RecaptchaTokenProvider._is_unauthenticated_url("https://flow.google.com/?pli=1")


# ── P0-2: MCP GenerationRateLimiter ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_rate_limiter_token_bucket_refill_and_disable() -> None:
    now = [100.0]
    limiter = GenerationRateLimiter(capacity=2, refill_seconds=10.0, clock=lambda: now[0])

    await limiter.acquire("flow_generate_image")
    await limiter.acquire("flow_generate_image")

    with pytest.raises(RateLimitedError) as exc_info:
        await limiter.acquire("flow_generate_image")
    err = exc_info.value
    assert err.error_code == ERR_RATE_LIMITED
    assert err.charged == "no"
    assert err.next_action == "retry_after"
    assert err.details["retry_after_seconds"] == 10

    # Advance 10s -> 1 token refilled
    now[0] += 10.0
    await limiter.acquire("flow_generate_image")

    # Disabled when capacity == 0
    disabled = GenerationRateLimiter(capacity=0, refill_seconds=20.0)
    assert disabled.enabled is False
    for _ in range(20):
        await disabled.acquire("flow_generate_image")


@pytest.mark.asyncio
async def test_mcp_rate_limiter_skips_idempotent_replay_and_blocks_burst(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gflow.mcp._jobs import JobStore

    monkeypatch.setenv(RATE_LIMIT_CAPACITY_ENV, "1")
    monkeypatch.setenv(RATE_LIMIT_REFILL_ENV, "60")

    class FakeClient:
        async def __aenter__(self) -> "FakeClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def close(self) -> None:
            return None

        async def generate_image(self, *args: Any, **kwargs: Any) -> list[MediaItem]:
            return [
                MediaItem(
                    id="m1",
                    project_id="p1",
                    media_type="image",
                    status="completed",
                    image_url="https://example.com/1.png",
                )
            ]

        async def poll_media(self, ids: list[str], wait: bool = False) -> list[MediaItem]:
            return [
                MediaItem(
                    id="m1",
                    project_id="p1",
                    media_type="image",
                    status="completed",
                    image_url="https://example.com/1.png",
                )
            ]

    mcp = create_server(
        profile="default",
        client_factory=lambda: FakeClient(),  # type: ignore[arg-type,return-value]
        job_store=JobStore(tmp_path / "jobs.json"),
    )

    gen_tool = await mcp.get_tool("flow_generate_image")
    fn = gen_tool.fn  # type: ignore[union-attr]

    # First call consumes the single token
    res1 = await fn(prompt="a cat", project_id="p1", idempotency_key="k1")
    assert res1["idempotent_replay"] is False

    # Replaying with the same idempotency_key must NOT consume another token
    res2 = await fn(prompt="a cat", project_id="p1", idempotency_key="k1")
    assert res2["idempotent_replay"] is True

    # A brand new prompt hits the local rate limiter with structured JSON ToolError
    with pytest.raises(ToolError) as exc_info:
        await fn(prompt="another cat", project_id="p1", idempotency_key="k2")
    payload = json.loads(str(exc_info.value))
    assert payload["error_code"] == ERR_RATE_LIMITED
    assert payload["error"]["charged"] == "no"
    assert payload["error"]["next_action"] == "retry_after"


# ── P0-3: Credit budget guard (max_credits) ───────────────────────────────────


def test_budget_helpers_resolve_and_estimate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(MAX_CREDITS_ENV, raising=False)
    assert resolve_max_credits(None) is None
    assert resolve_max_credits(0) == 0

    monkeypatch.setenv(MAX_CREDITS_ENV, "25")
    assert resolve_max_credits(None) == 25
    assert resolve_max_credits(10) == 10

    with pytest.raises(ValidationError):
        resolve_max_credits(-1)

    models = [
        ModelVariant(
            key="veo_3_1_t2v_fast_ultra",
            family_id="f1",
            family_title="Veo 3.1 Fast",
            kind="video",
            credits_by_tier={1: 20, 2: 10},
        )
    ]
    assert estimate_credits_from_catalog(models, "veo_3_1_t2v_fast_ultra", service_tier=2, count=2) == 20
    # Unknown tier falls back conservatively to max tier cost (20 * 2 = 40)
    assert estimate_credits_from_catalog(models, "veo_3_1_t2v_fast_ultra", service_tier=None, count=2) == 40

    with pytest.raises(CreditCapExceededError) as exc_info:
        enforce_credit_cap(
            estimated_credits=40,
            max_credits=20,
            model_key="veo_3_1_t2v_fast_ultra",
            count=2,
            service_tier=1,
        )
    err = exc_info.value
    assert err.error_code == ERR_INVALID_INPUT
    assert err.retriable is False
    assert err.charged == "no"
    assert err.next_action == "fix_input"
    assert err.details["estimated_credits"] == 40
    assert err.details["max_credits"] == 20


@pytest.mark.asyncio
async def test_client_generate_video_aborts_before_submit_when_over_max_credits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage_state.json"
    storage.write_text(json.dumps({"cookies": [], "origins": []}), encoding="utf-8")

    class DummyRpc:
        _on_auth_expired = None

        async def call(self, rpc_id: str, payload: Any) -> Any:
            raise AssertionError(f"Unexpected RPC call {rpc_id}")

    client = FlowClient(DummyRpc(), storage_state_path=storage)  # type: ignore[arg-type]
    client._cached_models = [
        ModelVariant(
            key="veo_3_1_t2v_fast_ultra",
            family_id="f1",
            family_title="Veo 3.1 Fast",
            kind="video",
            credits_by_tier={1: 20, 2: 10},
        )
    ]
    client._cached_model_keys = {"video": {"veo_3_1_t2v_fast_ultra"}}
    client._cached_service_tier = 1

    # Should fail pre-flight without touching _call_guarded or resolving project
    with pytest.raises(CreditCapExceededError) as exc_info:
        await client.generate_video(
            "p1",
            "ocean waves",
            model="veo_3_1_t2v_fast_ultra",
            count=2,
            max_credits=30,
        )
    assert exc_info.value.details["estimated_credits"] == 40
    assert exc_info.value.charged == "no"


@pytest.mark.asyncio
async def test_client_upsample_image_2k_passes_max_credits_zero(tmp_path: Path) -> None:
    storage = tmp_path / "storage_state.json"
    storage.write_text(json.dumps({"cookies": [], "origins": []}), encoding="utf-8")

    class DummyRpc:
        _on_auth_expired = None

    client = FlowClient(DummyRpc(), storage_state_path=storage)  # type: ignore[arg-type]
    # 2K is known 0 credits, so _enforce_credit_budget(max_credits=0) must pass cleanly
    await client._enforce_credit_budget("image_upsample_2k", count=1, max_credits=0, known_unit_cost=0)
    # 4K with simulated 50-credit catalog cost fails max_credits=0
    with pytest.raises(CreditCapExceededError):
        await client._enforce_credit_budget("image_upsample_4k", count=1, max_credits=0, known_unit_cost=50)
