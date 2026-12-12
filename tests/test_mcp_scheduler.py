"""Offline scheduling tests. No real account, sleeps or generation."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp.exceptions import ToolError

from gflow._recaptcha import _parse_mutation_response
from gflow.client import FlowClient
from gflow.exceptions import (
    ProfileLockedError, QuotaExceededError, RateLimitedError, RiskChallengedError, ValidationError,
)
from gflow.mcp._jobs import JobStore, STALE_RUNNING_JOB_SECONDS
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
    clock.now += STALE_RUNNING_JOB_SECONDS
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
    assert error["next_action"] == "reconcile" and not error["retriable"]
    assert error["details"]["job_id"] in (await status())["pending_job_ids"]
    assert (await status())["retry_after_seconds"] > 0


@pytest.mark.parametrize("signal", [RateLimitedError, QuotaExceededError, RiskChallengedError])
async def test_optional_catalog_never_swallows_stop(signal):
    client = SimpleNamespace(_cached_model_keys=None, list_models=AsyncMock(side_effect=signal("stop")))
    with pytest.raises(signal):
        await FlowClient._get_valid_model_keys(client, "video")
