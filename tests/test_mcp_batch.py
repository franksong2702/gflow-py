import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp.exceptions import ToolError

from gflow._mcp_pause import PauseStore
from gflow.exceptions import GenerationError
from gflow.mcp._batch import BatchStore
from gflow.mcp.server import create_server
from gflow.types import MediaItem


@pytest.fixture
def batch(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    client = MagicMock()
    client.__aenter__.return_value = client
    client.generate_image = AsyncMock(side_effect=[
        [MediaItem(mid, "proj", status="running")] for mid in ("a", "c", "a2")
    ])
    client.generate_video = AsyncMock(side_effect=[
        [MediaItem(mid, "proj", status="running")] for mid in ("b", "b2")
    ])

    async def poll(ids, **kwargs):
        return [MediaItem(mid, "proj", image_url="https://example.org/ready") for mid in ids]

    client.poll_media = AsyncMock(side_effect=poll)
    steps = [
        dict(op="generate_image", step_id="first", prompt="private prompt"),
        dict(op="generate_video", step_id="second", prompt="move", start_frame="$first"),
        dict(op="generate_image", step_id="third", prompt="independent"),
    ]
    return client, steps


def endpoint(client):
    server = create_server(profile="work", client_factory=lambda: client)

    async def call(action, steps=None, **kwargs):
        if steps is not None:
            kwargs["steps"] = steps
        return await (await server.get_tool("flow_batch_" + action)).fn(
            project_id="proj", batch_key="movie", **kwargs,
        )

    return call


async def test_three_shots_restart_and_targeted_edit(batch):
    client, steps = batch
    call = endpoint(client)
    a = await call("submit", steps)
    assert a["current_step"] == "second"
    assert await call("submit", steps) == a
    client.poll_media.side_effect = None
    client.poll_media.return_value = [MediaItem("b", "proj", status="running")]
    assert (await call("resume", steps))["status"] == "running"
    client.generate_video.assert_awaited_once()
    assert client.generate_video.await_args.kwargs["start_frame"] == "a"
    again = endpoint(client)
    assert (await again("status"))["steps"][1]["media_ids"] == ["b"]
    client.poll_media.side_effect = [
        [MediaItem(mid, "proj", image_url="ready")] for mid in ("b", "c", "a2", "b2")
    ]
    assert (await again("resume", steps))["current_step"] == "third"
    assert (await again("resume", steps))["status"] == "completed"
    assert client.generate_image.await_count == 2
    client.generate_video.assert_awaited_once()
    steps[0]["prompt"] = "changed"
    with pytest.raises(ToolError, match="revision"):
        await again("resume", steps)
    changed = await again("resume", steps, expected_revision=1)
    assert changed["revision"] == 2 and changed["current_step"] == "second"
    finished = await again("resume", steps)
    assert [r["media_ids"] for r in finished["steps"]] == [["a2"], ["b2"], ["c"]]
    assert client.generate_video.await_args.kwargs["start_frame"] == "a2"
    assert client.generate_image.await_count == 3
    raw = BatchStore("work", "proj", "movie").path.read_text()
    assert "private prompt" not in raw and "https://" not in raw


async def test_unknown_submission_is_never_retried(batch):
    client, steps = batch
    client.generate_image.side_effect = GenerationError("response lost")
    with pytest.raises(ToolError, match="reconcile"):
        await endpoint(client)("submit", steps)
    restarted = endpoint(client)
    assert (await restarted("resume", steps))["status"] == "uncertain"
    client.generate_image.assert_awaited_once()


async def test_duplicate_during_submit_and_cancelled_waiter(batch):
    client, steps = batch
    started, release = asyncio.Event(), asyncio.Event()

    async def submit(*args, **kwargs):
        started.set()
        await release.wait()
        return [MediaItem("a", "proj", status="running")]

    client.generate_image.side_effect = submit
    call = endpoint(client)
    first = asyncio.create_task(call("submit", steps))
    await asyncio.wait_for(started.wait(), 3)
    with pytest.raises(ToolError, match="advancing"):
        await call("resume", steps)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    with pytest.raises(ToolError, match="reconcile"):
        await call("resume", steps)
    release.set()
    await asyncio.sleep(0)
    assert (await call("resume", steps))["current_step"] == "second"
    client.generate_image.assert_awaited_once()


async def test_invalid_tail_and_risk_never_submit(batch):
    client, steps = batch
    call = endpoint(client)
    with pytest.raises(ToolError, match="INVALID_INPUT"):
        await call("submit", steps + [{"step_id": "bad", "op": "upload", "path": "/tmp"}])
    with pytest.raises(ToolError, match="NOT_FOUND"):
        await call("resume", steps)
    PauseStore("work").record("risk")
    with pytest.raises(ToolError) as err:
        await call("submit", steps)
    assert json.loads(str(err.value))["error_code"] == "RISK_CHALLENGED"
    assert (await call("status"))["status"] == "pending"
    client.generate_image.assert_not_called()


async def test_registered_tools_and_partial_output(batch):
    client, steps = batch
    server = create_server(profile="work", client_factory=lambda: client, restricted=True)
    args = dict(project_id="proj", batch_key="pair")
    with pytest.raises(ToolError, match="UUID"):
        await server.call_tool("flow_batch_submit", {**args, "steps": [dict(steps[0], refs=["local.png"])]})
    client.generate_image.assert_not_called()
    manifest = [dict(steps[0], count=2)]
    result = await server.call_tool("flow_batch_submit", {**args, "steps": manifest})
    assert result.structured_content["status"] == "uncertain"
    await server.call_tool("flow_batch_resume", {**args, "steps": manifest})
    client.generate_image.assert_awaited_once()


async def test_pruned_job_polls_saved_ids_without_resubmission(batch, tmp_path):
    from gflow.mcp._jobs import JobStore

    client, steps = batch
    client.poll_media.side_effect = None
    client.poll_media.return_value = [MediaItem("a", "proj", status="running")]
    first = await endpoint(client)("submit", steps)
    job = first["steps"][0]["job_id"]
    restarted = create_server(profile="work", client_factory=lambda: client,
                              job_store=JobStore(tmp_path / "empty-jobs.json"))
    resume = (await restarted.get_tool("flow_batch_resume")).fn
    client.poll_media.return_value = [MediaItem("a", "proj", image_url="ready")]
    result = await resume(project_id="proj", batch_key="movie", steps=steps)
    assert result["current_step"] == "second"
    assert result["steps"][0]["job_id"] == job
    client.poll_media.assert_awaited_with(["a"], wait=False)
    client.generate_image.assert_awaited_once()


async def test_upstream_not_found_does_not_trigger_second_poll(batch):
    from gflow.exceptions import NotFoundError

    client, steps = batch
    client.poll_media.side_effect = [[MediaItem("a", "proj", status="running")], NotFoundError("not indexed")]
    call = endpoint(client)
    await call("submit", steps)
    with pytest.raises(ToolError, match="NOT_FOUND"):
        await call("resume", steps)
    assert client.poll_media.await_count == 2
    assert (await call("status"))["status"] == "running"
    client.generate_image.assert_awaited_once()
