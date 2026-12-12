"""Offline scheduling tests. No real account, sleeps or generation."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastmcp.exceptions import ToolError

from gflow._recaptcha import _parse_mutation_response
from gflow.client import FlowClient
from gflow.exceptions import (
    AuthError, GenerationError, ProfileLockedError, QuotaExceededError, RateLimitedError, RpcError, RiskChallengedError, ValidationError,
)
from gflow.mcp._filelink import FileLinkSigner, FileTransferConfig
from gflow.mcp._jobs import JobStore
from gflow.mcp._ratelimit import GenerationRateLimiter
from gflow.mcp._scheduler import GenerationScheduler
from gflow.mcp.server import create_server
from gflow.types import MediaItem


@pytest.fixture
def local(monkeypatch):
    monkeypatch.setenv("GFLOW_MCP_MAX_PENDING_OUTPUTS", "4")
    clock = SimpleNamespace(now=0)
    return GenerationScheduler(GenerationRateLimiter(capacity=0), clock=lambda: clock.now), clock


async def test_reserve_before_io_and_release_on_cancel(local):
    scheduler, _ = local
    started = asyncio.Event()

    async def hold():
        async with scheduler.guard("video", 3):
            started.set()
            await asyncio.Event().wait()

    first = asyncio.create_task(hold())
    await started.wait()
    with pytest.raises(RateLimitedError) as error:
        async with scheduler.guard("image", 2):
            pytest.fail("capacity exceeded")
    assert error.value.details["reserved_outputs"] == 3
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    async with scheduler.guard("image", 4):
        pass


async def test_one_read_survives_lost_waiter_and_partial_results(local):
    scheduler, clock = local
    scheduler.track("job", ["a", "b", "c"])
    started, finish = asyncio.Event(), asyncio.Event()

    async def read(*args, **kwargs):
        started.set()
        await finish.wait()
        return [MediaItem("a", None, image_url="ready"), MediaItem("b", None, status="running")]

    client = SimpleNamespace(poll_media=AsyncMock(side_effect=read))
    first = asyncio.create_task(scheduler.poll(client, ["a", "b", "c"]))
    await started.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    second = asyncio.create_task(scheduler.poll(client, ["a", "b", "c"]))
    finish.set()
    assert len(await second) == 2
    assert client.poll_media.await_count == 1
    assert scheduler.status()["pending_outputs"] == 2
    clock.now += 1800
    assert scheduler.status()["pending_outputs"] == 0


@pytest.mark.parametrize("hint,delay", [("45", 45), ("Thu, 01 Jan 1970 00:01:40 GMT", 50), ("bad", 30)])
async def test_upstream_wait_shared_by_reads_and_writes(local, monkeypatch, hint, delay):
    scheduler, clock = local
    monkeypatch.setattr("gflow.exceptions.time.time", lambda: 50)
    with pytest.raises(RateLimitedError):
        async with scheduler.guard("video"):
            _parse_mutation_response("rpc", {"status": 429, "text": "", "retry_after": hint})
    clock.now += delay - 0.1
    client = SimpleNamespace(poll_media=AsyncMock(return_value=[]))
    with pytest.raises(RateLimitedError) as err:
        await scheduler.poll(client, ["m"])
    assert err.value.details["retry_after_seconds"] == 1
    client.poll_media.assert_not_awaited()
    with pytest.raises(RateLimitedError):
        async with scheduler.guard("image"):
            pytest.fail("too early")
    clock.now += 0.1
    await scheduler.poll(client, ["m"])
    client.poll_media.assert_awaited_once()


@pytest.mark.parametrize("signal", [RiskChallengedError, QuotaExceededError])
async def test_poll_signal_pauses_generation(local, signal):
    scheduler, clock = local
    scheduler.track("job", ["a", "b"])
    client = SimpleNamespace(poll_media=AsyncMock(side_effect=signal("stop", details={"settled_media_ids": ["a"]})))
    with pytest.raises(signal):
        await scheduler.poll(client, ["a", "b"])
    assert scheduler.status()["pending_outputs"] == 1
    clock.now += 3600
    with pytest.raises(signal):
        async with scheduler.guard("image"):
            pytest.fail("paused")
    client.poll_media = AsyncMock(return_value=[])
    if signal is RiskChallengedError:
        with pytest.raises(signal):
            await scheduler.poll(client, ["b"])
        client.poll_media.assert_not_awaited()
    else:
        assert await scheduler.poll(client, ["b"]) == []


async def test_local_rejections_do_not_pause_reads(monkeypatch):
    monkeypatch.setenv("GFLOW_MCP_MAX_PENDING_OUTPUTS", "1")
    scheduler = GenerationScheduler(GenerationRateLimiter(capacity=1))
    with pytest.raises(ValidationError):
        async with scheduler.guard("image", 2):
            pytest.fail("oversize")
    with pytest.raises(ProfileLockedError):
        async with scheduler.guard("image"):
            raise ProfileLockedError("busy")
    with pytest.raises(RateLimitedError) as err:
        async with scheduler.guard("video"):
            pytest.fail("bucket empty")
    assert err.value.details["source"] == "local_mcp_rate_limiter"
    assert scheduler.status()["retry_after_seconds"] == 0


async def test_mcp_replay_and_poll_after_capacity_rejection(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.setenv("GFLOW_MCP_MAX_PENDING_OUTPUTS", "2")
    pending = [MediaItem(mid, None, status="running") for mid in ("a", "b")]
    client = MagicMock()
    client.generate_video = AsyncMock(return_value=pending)
    client.poll_media = AsyncMock(return_value=pending)
    server = create_server(client_factory=lambda: client, job_store=JobStore(tmp_path / "jobs.json"))
    generate = (await server.get_tool("flow_generate_video")).fn
    status = (await server.get_tool("flow_scheduler_status")).fn
    poll = (await server.get_tool("flow_poll_media")).fn
    args = dict(prompt="test", count=2, wait=False, idempotency_key="same")
    job = await generate(**args)
    assert (await generate(**args))["idempotent_replay"]
    with pytest.raises(ToolError) as err:
        await generate(prompt="another", wait=False)
    assert json.loads(str(err.value))["error"]["details"]["pending_job_ids"] == [job["job_id"]]
    assert (await status())["pending_outputs"] == 2
    client.generate_video.assert_awaited_once()
    client.poll_media.return_value = [MediaItem(mid, None, video_url="ready") for mid in ("a", "b")]
    assert (await poll(job_id=job["job_id"]))["status"] == "completed"
    assert (await status())["pending_outputs"] == 0
    client.poll_media.side_effect = RateLimitedError("slow down")
    with pytest.raises(ToolError) as err:
        await generate(prompt="another", wait=False)
    error = json.loads(str(err.value))["error"]
    assert error["next_action"] == "retry_after" and error["retriable"]
    assert error["details"]["retry_after_seconds"] == 30
    assert error["details"]["job_id"] in (await status())["pending_job_ids"]
    assert (await status())["retry_after_seconds"] > 0


@pytest.mark.parametrize("signal", [RateLimitedError, QuotaExceededError, RiskChallengedError])
async def test_optional_catalog_never_swallows_stop(signal):
    client = SimpleNamespace(_cached_model_keys=None, list_models=AsyncMock(side_effect=signal("stop")))
    with pytest.raises(signal):
        await FlowClient._get_valid_model_keys(client, "video")


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.setenv("GFLOW_MCP_MAX_PENDING_OUTPUTS", "2")
    jobs = JobStore(tmp_path / "jobs.json")
    client = MagicMock()
    client.generate_video = AsyncMock(return_value=[MediaItem("m", None, status="running")])
    ft = FileTransferConfig(signer=FileLinkSigner(b"x" * 32), base_url="https://example.test")
    server = create_server(client_factory=lambda: client, job_store=jobs, file_transfer=ft)

    async def call(name, **kwargs):
        return await (await server.get_tool("flow_" + name)).fn(**kwargs)

    return SimpleNamespace(call=call, client=client, jobs=jobs, ft=ft, server=server)


@pytest.mark.parametrize("signal,action", [
    (AuthError, "reauth"), (QuotaExceededError, "wait"), (RiskChallengedError, "wait"),
    (RateLimitedError, "retry_after"), (RpcError, "wait"),
])
async def test_post_submit_recovery(service, signal, action):
    failure = RpcError("unavailable", code=503) if signal is RpcError else signal("stop")
    if signal is RateLimitedError:
        failure.details["retry_after_seconds"] = 45
    service.client.poll_media = AsyncMock(side_effect=failure)
    with pytest.raises(ToolError) as err:
        await service.call("generate_video", prompt="test", wait=False, idempotency_key="key")
    error = json.loads(str(err.value))["error"]
    assert error["next_action"] == action
    assert "Do not resubmit" in error["message"]
    assert error["details"]["resume_tool"] == "flow_poll_media"
    assert error["details"]["resubmit"] is False
    assert error["details"]["job_id"] == service.jobs.lookup(idempotency_key="key")["job_id"]
    if signal is RateLimitedError:
        assert error["details"]["retry_after_seconds"] == 45
    if signal is RpcError:
        assert error["details"]["upstream_code"] == 503
        assert not error["retriable"]
        service.client.poll_media = AsyncMock(return_value=[MediaItem("m", None, video_url="ready")])
        result = await service.call("poll_media", job_id=error["details"]["job_id"])
        assert result["status"] == "completed"
    service.client.generate_video.assert_awaited_once()


async def test_mutation_risk_stops_export_edits_and_preissued_link(service):
    url = service.ft.create_upload_link("project")["upload_url"]
    service.client.create_project = AsyncMock(side_effect=RiskChallengedError("stop"))
    with pytest.raises(ToolError, match="RISK_CHALLENGED"):
        await service.call("project_create")
    for name, args in [
        ("scene_export_mp4", {"scene_id": "s"}),
        ("scene_create", {}), ("scene_rename", {"scene_id": "s", "new_title": "title"}),
        ("project_delete", {"project_id": "p", "confirm": True}),
        ("save_video_frame", {"video_media_id": "v"}),
        ("create_upload_link", {}), ("upload_image", {"image_base64": "a"}),
        ("generate_video", {"prompt": "test"}),
    ]:
        with pytest.raises(ToolError, match="RISK_CHALLENGED"):
            await service.call(name, **args)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=service.server.http_app())) as client:
        response = await client.put(url, content=b"\x89PNG\r\n\x1a\nFAKEPNG", headers={"Content-Type": "image/png"})
    assert response.status_code == 403
    assert "RISK_CHALLENGED" in response.text
    service.client.upload_image.assert_not_called()
    service.client.export_scene_mp4.assert_not_called()
    service.client.generate_video.assert_not_called()
    assert (await service.call("scheduler_status"))["paused_reason"] == "RISK_CHALLENGED"


async def test_export_reserves_one_and_quota_allows_non_render_writes(service):
    async def export(*args, **kwargs):
        assert (await service.call("scheduler_status"))["reserved_outputs"] == 1
        raise QuotaExceededError("empty")

    service.client.export_scene_mp4 = AsyncMock(side_effect=export)
    with pytest.raises(ToolError, match="QUOTA_EXCEEDED"):
        await service.call("scene_export_mp4", scene_id="s")
    with pytest.raises(ToolError, match="QUOTA_EXCEEDED"):
        await service.call("generate_video", prompt="test")
    service.client.rename_project = AsyncMock(return_value=SimpleNamespace(to_dict=lambda: {"title": "new"}))
    assert await service.call("project_rename", project_id="p", new_title="new") == {"title": "new"}


@pytest.mark.parametrize("key", [None, "key"])
async def test_unknown_submission_holds_full_count_until_resolved(service, key):
    service.client.generate_video.side_effect = GenerationError("unknown")
    with pytest.raises(ToolError) as err:
        await service.call("generate_video", prompt="test", count=2, idempotency_key=key)
    jid = json.loads(str(err.value))["error"]["details"]["job_id"]
    assert (await service.call("poll_media", job_id=jid))["status"] == "uncertain"
    state = await service.call("scheduler_status")
    assert state["uncertain_job_ids"] == [jid]
    assert state["pending_outputs"] == state["uncertain_outputs"] == 2
    with pytest.raises(ToolError, match="RATE_LIMITED"):
        await service.call("generate_video", prompt="another")
    service.client.generate_video.assert_awaited_once()
    await service.jobs.update_job(jid, {"status": "completed"})
    assert (await service.call("scheduler_status"))["pending_outputs"] == 0


async def test_independent_ttl_releases_missing_and_unknown(monkeypatch):
    monkeypatch.setenv("GFLOW_MCP_MAX_PENDING_OUTPUTS", "3")
    monkeypatch.setenv("GFLOW_MCP_PENDING_TTL_SECONDS", "1200")
    now = 0
    scheduler = GenerationScheduler(GenerationRateLimiter(capacity=0), clock=lambda: now)
    scheduler.track("known", ["m"])
    with pytest.raises(GenerationError):
        async with scheduler.guard("video", 2, job_id="lost"):
            raise GenerationError("unknown")
    now = 1199
    assert scheduler.status()["pending_outputs"] == 3
    now += 1
    assert scheduler.status()["pending_outputs"] == 0


async def test_long_hint_limits_sleep_without_early_request(local):
    scheduler, clock = local
    with pytest.raises(RateLimitedError) as err:
        with scheduler.mutation():
            raise RateLimitedError.from_http("rpc", "86400")
    assert err.value.details["retry_after_seconds"] == 900
    assert err.value.details["upstream_retry_after_seconds"] == 86400
    clock.now += 900
    client = SimpleNamespace(poll_media=AsyncMock(return_value=[]))
    with pytest.raises(RateLimitedError):
        await scheduler.poll(client, ["m"])
    client.poll_media.assert_not_awaited()
    assert scheduler.status()["cooldown_remaining_seconds"] == 85500
    clock.now = 86399
    with pytest.raises(RateLimitedError):
        scheduler.check_mutation()
    assert scheduler.status()["retry_after_seconds"] == 1
    clock.now += 1
    await scheduler.poll(client, ["m"])
    client.poll_media.assert_awaited_once()


@pytest.mark.parametrize("hint,seconds", [
    ("86401", 86401),
    ("Sat, 03 Jan 1970 00:00:00 GMT", 172800),
    ("not a date", None),
])
async def test_invalid_cooldown_keeps_diagnostics_and_expires(local, monkeypatch, hint, seconds):
    scheduler, clock = local
    monkeypatch.setattr("gflow.exceptions.time.time", lambda: 0)
    with pytest.raises(RateLimitedError) as err:
        with scheduler.mutation():
            raise RateLimitedError.from_http("rpc", hint)
    details = err.value.details
    assert details["retry_after_seconds"] == 30
    assert details["upstream_retry_after_seconds"] == seconds
    assert details["retry_after_raw"] == hint
    assert scheduler.status()["cooldown_remaining_seconds"] == 30
    clock.now = 29
    with pytest.raises(RateLimitedError):
        scheduler.check_mutation()
    clock.now = 30
    scheduler.check_mutation()


async def test_concurrent_invalid_hint_cannot_replace_valid_cooldown(local):
    scheduler, clock = local
    with pytest.raises(RateLimitedError):
        with scheduler.mutation():
            try:
                with scheduler.mutation():
                    raise RateLimitedError.from_http("rpc", "600")
            except RateLimitedError:
                raise RateLimitedError.from_http("rpc", "999999")
    clock.now = 30
    assert scheduler.status()["cooldown_remaining_seconds"] == 570


async def test_default_capacity_is_one(monkeypatch):
    monkeypatch.delenv("GFLOW_MCP_MAX_PENDING_OUTPUTS", raising=False)
    scheduler = GenerationScheduler(GenerationRateLimiter(capacity=0))
    assert scheduler.status()["max_outputs"] == 1
    with pytest.raises(ValidationError):
        async with scheduler.guard("video", 2, job_id="pair"):
            pytest.fail("oversized submission")
    scheduler.track("a", ["m"])
    with pytest.raises(RateLimitedError):
        async with scheduler.guard("image", 1, job_id="second"):
            pytest.fail("capacity already in use")


async def test_default_mutation_spacing(monkeypatch, tmp_path):
    from gflow import _recaptcha

    monkeypatch.delenv("GFLOW_MIN_MUTATION_INTERVAL", raising=False)
    provider = _recaptcha.RecaptchaTokenProvider(tmp_path / "storage")
    sleep = AsyncMock()
    monkeypatch.setattr(_recaptcha.asyncio, "sleep", sleep)
    monkeypatch.setattr(_recaptcha, "time", SimpleNamespace(monotonic=lambda: 100))
    monkeypatch.setattr(_recaptcha.random, "uniform", lambda low, high: high)
    await provider._pace_unlocked()
    sleep.assert_not_awaited()
    provider._last_mutation_ts = 97
    await provider._pace_unlocked()
    sleep.assert_awaited_once_with(32.0)


async def test_image_wait_backs_off_and_caps(monkeypatch):
    from gflow._client import image

    sleep = AsyncMock()
    monkeypatch.setattr(image.asyncio, "sleep", sleep)
    pending = MediaItem("m", "p", status="running")
    ready = MediaItem("m", "p", image_url="ready")
    results = iter([[pending]] * 5 + [[ready]])
    monkeypatch.setattr(image, "parse_poll_image_status_resp", lambda *a, **kw: next(results))
    client = SimpleNamespace(_rpc=AsyncMock())
    assert await FlowClient.poll_image_status(client, ["m"], wait=True) == [ready]
    assert [call.args[0] for call in sleep.await_args_list] == [10, 15, 22.5, 30, 30]


@pytest.mark.parametrize("initial", [-1, 0, 0.1])
def test_small_intervals_back_off(initial):
    from itertools import islice
    from gflow._polling import poll_delays

    assert list(islice(poll_delays(initial), 3)) == [1, 1.5, 2.25]


async def test_slow_submission_returns_durable_job_before_poll(service, monkeypatch):
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr("gflow.mcp.server.time", SimpleNamespace(monotonic=lambda: clock.now))

    async def submit(*args, **kwargs):
        clock.now += 51
        return [MediaItem("m", None, status="running")]

    service.client.generate_video.side_effect = submit
    service.client.poll_media = AsyncMock(return_value=[MediaItem("m", None, video_url="ready")])
    args = dict(prompt="test", wait=True, idempotency_key="slow")
    job = await service.call("generate_video", **args)
    assert job["status"] == "running" and job["items"] == []
    assert job["media_ids"] == ["m"]
    assert job["job_id"] == service.jobs.lookup(idempotency_key="slow")["job_id"]
    service.client.poll_media.assert_not_awaited()
    assert (await service.call("poll_media", job_id=job["job_id"]))["status"] == "completed"
    assert (await service.call("generate_video", **args))["idempotent_replay"]
    service.client.generate_video.assert_awaited_once()


async def test_budget_expiry_leaves_shared_read_intact(service, monkeypatch):
    release = asyncio.Event()

    async def slow_read(*args, **kwargs):
        await release.wait()
        return [MediaItem("m", None, video_url="ready")]

    service.client.poll_media = AsyncMock(side_effect=slow_read)
    monkeypatch.setattr("gflow.mcp.server.GENERATION_RESPONSE_BUDGET_SECONDS", 0.2)
    job = await service.call("generate_video", prompt="test", wait=True, idempotency_key="key")
    assert job["status"] == "running" and job["media_ids"] == ["m"]
    service.client.poll_media.assert_awaited_once()
    # Release only when the next caller enters the same scheduler read.
    poll = GenerationScheduler.poll

    async def resume(self, client, ids):
        release.set()
        return await poll(self, client, ids)

    monkeypatch.setattr(GenerationScheduler, "poll", resume)
    assert (await service.call("poll_media", job_id=job["job_id"]))["status"] == "completed"
    service.client.poll_media.assert_awaited_once()
    service.client.generate_video.assert_awaited_once()
