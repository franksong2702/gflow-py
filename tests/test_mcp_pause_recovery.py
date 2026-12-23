"""Offline account-stop recovery, discovery and concurrent media reads."""

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner
from fastmcp.exceptions import ToolError

from gflow._mcp_pause import PauseStore
from gflow.cli.main import cli
from gflow.exceptions import GFlowError, QuotaExceededError, RiskChallengedError
from gflow.mcp._ratelimit import GenerationRateLimiter
from gflow.mcp._scheduler import GenerationScheduler
from gflow.mcp.server import create_server
from gflow.types import MediaItem


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))


@pytest.mark.parametrize("reason,signal", [("risk", RiskChallengedError), ("quota", QuotaExceededError)])
async def test_operator_recovery_survives_restart_and_only_risk_is_shared(reason, signal):
    client = MagicMock()
    client.generate_video = AsyncMock(side_effect=signal("private upstream message"))
    first = create_server(profile="work", client_factory=lambda: client)
    with pytest.raises(ToolError, match=signal.error_code):
        await (await first.get_tool("flow_generate_video")).fn(prompt="test", wait=False)

    markers = PauseStore("work")._markers(reason)
    assert len(markers) == 2 and markers[0].parent / f"mcp-{reason}.pause" in markers
    for marker in markers:
        assert "private" not in marker.read_text()
        assert json.loads(marker.read_text())["reason"] == reason
        os.utime(marker, (1_600_000_000, 1_600_000_000))
    restarted = create_server(profile="work", client_factory=lambda: client)
    status = (await restarted.get_tool("flow_scheduler_status")).fn
    assert (await status())["paused_reason"] == signal.error_code
    with pytest.raises(ToolError, match=signal.error_code):
        await (await restarted.get_tool("flow_generate_video")).fn(prompt="test", wait=False)
    client.generate_video.assert_awaited_once()
    other = create_server(profile="other")
    assert (await (await other.get_tool("flow_scheduler_status")).fn())["paused_reason"] == (
        "RISK_CHALLENGED" if reason == "risk" else None)
    args = ["--json", "-p", "work", "mcp", "resume", "--reason", reason]
    runner = CliRunner()
    assert runner.invoke(cli, args).exit_code != 0
    assert (await status())["paused_reason"] == signal.error_code
    result = runner.invoke(cli, [*args, "--confirm"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["cleared"] is True
    assert (await status())["paused_reason"] is None
    client.generate_video.assert_awaited_once()


def test_operator_clear_is_reason_specific():
    store = PauseStore("work")
    store.record("risk")
    store.record("quota")
    for marker in store._markers("risk"):
        os.utime(marker, (1, 1))
    assert store.active() == "risk"
    result = CliRunner().invoke(cli, ["-p", "work", "mcp", "resume", "--reason", "risk", "--confirm"])
    assert result.exit_code == 0
    assert store.active() == "quota"


def test_storage_failure_keeps_original_stop(monkeypatch):
    def fail(*args):
        raise PermissionError("unavailable")

    scheduler = GenerationScheduler(GenerationRateLimiter(), profile="work")
    monkeypatch.setattr(PauseStore, "record", fail)
    with pytest.raises(RiskChallengedError) as err:
        with scheduler.mutation():
            raise RiskChallengedError("stop")
    assert err.value.details["pause_storage_error"]
    assert scheduler.status()["pause_storage_error"]
    with pytest.raises(RiskChallengedError):
        scheduler.check_mutation()


def test_unreadable_pause_fails_closed(monkeypatch):
    scheduler = GenerationScheduler(GenerationRateLimiter(), profile="work")

    def fail(*args):
        raise PermissionError("unavailable")

    monkeypatch.setattr(PauseStore, "active", fail)
    assert scheduler.status()["pause_storage_error"]
    assert scheduler.status()["paused_reason"] == "PAUSE_STATE_UNREADABLE"
    with pytest.raises(GFlowError) as err:
        scheduler.check_mutation()
    assert err.value.error_code == "INTERNAL"
    assert err.value.details["cause"] == "PAUSE_STATE_UNREADABLE"


async def test_local_status_discovery():
    server = create_server(client_factory=lambda: pytest.fail("unexpected connection"))
    names = [tool.name for tool in await server.list_tools()]
    assert names.count("flow_scheduler_status") == 1
    assert "flow_capabilities" in names and "flow_preflight" in names
    assert "flow_scheduler_resume" not in names
    status = await server.get_tool("flow_scheduler_status")
    assert status.parameters["properties"] == {}
    assert status.output_schema["type"] == "object"
    assert (await status.fn())["paused_reason"] is None


async def test_poll_set_coalescing_restores_order_and_duplicates_after_cancellation():
    scheduler = GenerationScheduler(GenerationRateLimiter())
    scheduler.track("job", ["a", "b", "missing"])
    started, finish = asyncio.Event(), asyncio.Event()

    async def read(ids, *, wait):
        started.set()
        await finish.wait()
        return [MediaItem("b", None, status="running"), MediaItem("a", None, video_url="done")]

    client = SimpleNamespace(poll_media=AsyncMock(side_effect=read))
    first = asyncio.create_task(scheduler.poll(client, ["b", "a", "missing"]))
    await started.wait()
    second = asyncio.create_task(scheduler.poll(client, ["a", "missing", "b", "a"]))
    third = asyncio.create_task(scheduler.poll(client, ["b", "missing", "a"]))
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    finish.set()
    assert [row.id for row in await second] == ["a", "b", "a"]
    assert [row.id for row in await third] == ["b", "a"]
    client.poll_media.assert_awaited_once_with(["a", "b", "missing"], wait=False)
    assert scheduler.status()["pending_outputs"] == 2
    await scheduler.poll(client, ["a", "b", "missing"])
    assert client.poll_media.await_count == 2
