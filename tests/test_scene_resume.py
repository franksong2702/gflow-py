"""Exercise caller-driven exports through MCP with a synthetic RPC transport."""
import asyncio
import base64
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp.exceptions import ToolError

from gflow._client.scene import _SceneMixin
from gflow._proto import RPC_EXPORT_SCENE_POLL, RPC_EXPORT_SCENE_START
from gflow.exceptions import RateLimitedError, RpcError
from gflow.mcp.server import create_server
from gflow.types import Scene, SceneClip

PID = "00000000-0000-0000-0000-000000000001"
ARGS = dict(project_id=PID, scene_id="film", idempotency_key="cut-1")
HANDLE = "private-render-id"


@pytest.fixture
def studio(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    clips = [SceneClip(None, "film", "wf", mid, i, 5, 0.5, 3.5) for i, mid in enumerate(("a", "b", "c"))]

    class Client(_SceneMixin):
        def __init__(self):
            self._rpc = MagicMock()
            self._rpc.call = AsyncMock(return_value=[None, HANDLE])
            self.get_scene = AsyncMock(return_value=Scene("film", PID, "title", clips=clips))

        async def __aenter__(self):
            return self

    c = Client()

    def connect(profile="studio"):
        server = create_server(profile=profile, client_factory=lambda: c, restricted=True)

        async def step(**kwargs):
            result = await server.call_tool("flow_scene_export_step", {**ARGS, **kwargs})
            assert HANDLE not in str(result.structured_content)
            return result.structured_content

        step.server = server
        return step

    return c, connect


async def test_restart_poll_only_order_and_trims(studio, tmp_path, monkeypatch):
    client, connect = studio
    step = connect()
    with pytest.raises(ToolError, match="NOT_FOUND"):
        await step()
    started = await step(start=True)
    assert started["status"] == "running" and started["retry_after_seconds"] > 0
    assert (await step(start=True))["job_id"] == started["job_id"]
    assert (await step())["status"] == "running"
    client._rpc.call.assert_awaited_once()
    rid, payload = client._rpc.call.await_args.args
    assert rid == RPC_EXPORT_SCENE_START
    assert [item[0] for item in payload[0]] == ["a", "b", "c"]
    assert payload[0][1][2:] == [[0, 500_000_000], [3, 500_000_000]]
    again = connect()
    public = await again.server.call_tool("flow_poll_media", {"job_id": started["job_id"]})
    assert HANDLE not in str(public.structured_content)
    for changed in [dict(scene_id="other"), dict(project_id=PID[:-1]+"2")]:
        with pytest.raises(ToolError):
            await again(**changed)
    with pytest.raises(ToolError):
        await connect("other")()
    monkeypatch.setattr("gflow.mcp._scene_export._now", lambda: 10**10)
    from test_media_probe import build_mp4
    mp4 = build_mp4(720, 1280)
    client._rpc.call.return_value = [3, None, None, None, base64.b64encode(mp4).decode()]
    result = await again()
    assert result["status"] == "completed" and result["job_id"] == started["job_id"]
    assert (tmp_path / "exports" / result["export_filename"]).read_bytes() == mp4
    assert client._rpc.call.await_args.args == (RPC_EXPORT_SCENE_POLL, [HANDLE])
    assert (await connect()())["sha256"] == result["sha256"]
    assert client._rpc.call.await_count == 2
    client.get_scene.assert_awaited_once()
    assert HANDLE not in (tmp_path / "jobs.json").read_text()
    (tmp_path / "exports" / result["export_filename"]).unlink()
    with pytest.raises(ToolError, match="missing or changed"):
        await again(start=True)
    assert client._rpc.call.await_count == 2


async def test_start_is_claimed_before_dispatch_and_lost_response_stays_blocked(studio, tmp_path):
    client, connect = studio

    async def lost(*args, **kwargs):
        record, = json.loads((tmp_path / "jobs.json").read_text())["jobs"].values()
        assert record["status"] == "uncertain"
        raise RpcError("lost")

    client._rpc.call.side_effect = lost
    initial = connect()
    with pytest.raises(ToolError, match="reconcile"):
        await initial(start=True)
    capacity = await initial.server.call_tool("flow_scheduler_status", {})
    assert capacity.structured_content["pending_outputs"] == 1
    step = connect()
    assert (await step())["status"] == "uncertain"
    assert (await step(start=True))["status"] == "uncertain"
    client._rpc.call.assert_awaited_once()


async def test_export_never_silently_drops_missing_shot(studio):
    client, connect = studio
    client.get_scene.return_value.clips.append(SceneClip(None, "film", "wf2", None, 3))
    with pytest.raises(ToolError, match="clip"):
        await connect()(start=True)
    client._rpc.call.assert_not_called()


async def test_poll_cooldown_survives_restart_and_render_failure_is_terminal(studio, monkeypatch):
    client, connect = studio
    step = connect()
    await step(start=True)
    clock = [10**10]
    monkeypatch.setattr("gflow.mcp._scene_export._now", lambda: clock[0])
    client._rpc.call.side_effect = [RateLimitedError("wait", details={"retry_after_seconds": 45}), [4]]
    with pytest.raises(ToolError, match="RATE_LIMITED"):
        await step()
    again = connect()
    assert (await again())["retry_after_seconds"] == 45
    clock[0] += 46
    assert (await again())["status"] == "failed"
    assert (await again(start=True))["status"] == "failed"
    assert client._rpc.call.await_count == 3


async def test_simultaneous_polls_only_read_once_and_bad_download_is_not_final(studio, monkeypatch):
    client, connect = studio
    step = connect()
    await step(start=True)
    monkeypatch.setattr("gflow.mcp._scene_export._now", lambda: 10**10)
    client._rpc.call.return_value = [3, None, None, None, "https://example.org/temporary"]
    client._rpc.download_bytes = AsyncMock(return_value=(b"<html>not a movie", None))
    results = await asyncio.gather(step(), step(), return_exceptions=True)
    assert any(isinstance(r, ToolError) for r in results)
    assert client._rpc.call.await_count == 2
    assert (await step(start=True))["status"] == "running"


async def test_restarted_export_keeps_capacity_until_settled(studio, monkeypatch):
    client, connect = studio
    started = await connect()(start=True)
    again = connect()
    async def status():
        return (await again.server.call_tool("flow_scheduler_status", {})).structured_content

    assert (await status())["pending_job_ids"] == [started["job_id"]]
    monkeypatch.setattr("gflow.mcp._scene_export._now", lambda: 10**10)
    client._rpc.call.return_value = [5]
    assert (await again())["status"] == "failed"
    assert (await status())["pending_outputs"] == 0


async def test_export_download_inspect_and_replay_without_render(studio, tmp_path, monkeypatch):
    import shutil
    import subprocess
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and FFprobe required for synthetic media")

    clip = tmp_path / "cut.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=96x64:rate=8:duration=1",
                    "-c:v", "mpeg4", str(clip)], check=True, timeout=15)
    client, connect = studio
    started = await connect()(start=True)
    monkeypatch.setattr("gflow.mcp._scene_export._now", lambda: 10**10)
    client._rpc.call.return_value = [3, None, None, None, "https://example.org/temporary"]
    client._rpc.download_bytes = AsyncMock(return_value=(clip.read_bytes(), "video/mp4"))
    done = await connect()()
    assert done["status"] == "completed" and done["job_id"] == started["job_id"]
    again = connect()
    result = await again.server.call_tool("flow_inspect_export", {"job_id": done["job_id"]})
    assert result.structured_content["decoded"] and result.structured_content["width"] == 96
    assert result.structured_content["flags"] == []
    assert (await again(start=True))["sha256"] == done["sha256"]
    assert client._rpc.call.await_count == 2
    client._rpc.download_bytes.assert_awaited_once()
    assert "temporary" not in (tmp_path / "jobs.json").read_text()
