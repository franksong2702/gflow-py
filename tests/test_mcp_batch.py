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
    monkeypatch.setenv("GFLOW_MCP_MAX_PENDING_OUTPUTS", "2")  # Exercise multi-output recovery.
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

    async def call(tool_name, steps=None, **kwargs):
        if steps is not None:
            kwargs["steps"] = steps
        return await (await server.get_tool("flow_batch_" + tool_name)).fn(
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
    with pytest.raises(ToolError, match="in flight"):
        await call("resolve", **decision("missing"))
    release.set()
    await asyncio.sleep(0)
    with pytest.raises(ToolError, match="durable job"):
        await call("resolve", **decision("missing"))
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


def decision(action, **kwargs):
    return dict(step_id="first", expected_revision=1, action=action, **kwargs)


async def test_found_verifies_each_output_and_supplies_downstream_reference(batch):
    client, steps = batch
    client.generate_image.side_effect = GenerationError("response lost")
    call = endpoint(client)
    with pytest.raises(ToolError):
        await call("submit", steps)
    client.get_media = AsyncMock(return_value=MediaItem("asset", "proj", media_type="image", image_url="ready"))
    result = await call("resolve", **decision("found", media_ids=["asset"]))
    assert result["revision"] == 2 and result["current_step"] == "second"
    client.generate_video.assert_not_called()
    await endpoint(client)("resume", steps, expected_revision=2)
    assert client.generate_video.await_args.kwargs["start_frame"] == "asset"
    client.generate_image.assert_awaited_once()


@pytest.mark.parametrize("item", [
    MediaItem("asset", "other", media_type="image", image_url="ready"),
    MediaItem("asset", "proj", media_type="video", video_url="ready"),
    MediaItem("other", "proj", media_type="image", image_url="ready"),
    MediaItem("asset", "proj", media_type="image", status="failed"),
    MediaItem("asset", "proj", media_type="image", status="running"),
    MediaItem("asset", "proj", media_type="image", thumbnail_url="preview"),
])
async def test_found_rejects_wrong_or_unready_media_without_mutating(batch, item):
    client, steps = batch
    client.generate_image.side_effect = GenerationError("lost")
    call = endpoint(client)
    with pytest.raises(ToolError):
        await call("submit", steps)
    before = await call("status")
    client.get_media = AsyncMock(return_value=item)
    with pytest.raises(ToolError, match="INVALID_INPUT"):
        await call("resolve", **decision("found", media_ids=["asset"]))
    assert await call("status") == before


async def test_partial_requires_explicit_consent(batch):
    client, steps = batch
    steps = [dict(steps[0], count=2)]
    call = endpoint(client)
    assert (await call("submit", steps))["status"] == "uncertain"
    for ids in [[], ["a"], ["a", "a"], ["a", "b", "c"]]:
        with pytest.raises(ToolError):
            await call("resolve", **decision("found", media_ids=ids))
    client.get_media.assert_not_called()
    client.get_media = AsyncMock(return_value=MediaItem("a", "proj", media_type="image", image_url="ready"))
    final = await call("resolve", **decision("found", media_ids=["a"], accept_partial=True))
    assert final["status"] == "completed" and final["steps"][0]["accepted_partial"]
    client.generate_image.assert_awaited_once()


async def test_missing_releases_capacity_and_uses_fresh_key_once(batch, monkeypatch):
    monkeypatch.setenv("GFLOW_MCP_MAX_PENDING_OUTPUTS", "1")
    client, steps = batch
    call = endpoint(client)
    client.generate_image.side_effect = [GenerationError("lost"), [MediaItem("new", "proj")]]
    with pytest.raises(ToolError):
        await call("submit", steps)
    original = (await call("status"))["steps"][0]["idempotency_key"]
    with pytest.raises(ToolError):
        await call("resolve", **decision("retry"))
    pending = await call("resolve", **decision("missing"))
    assert pending["steps"][0]["attempt"] == 1
    assert pending["status"] == "pending" and pending["revision"] == 2
    client.generate_image.assert_awaited_once()
    with pytest.raises(ToolError, match="Stale revision"):
        await call("resolve", **decision("missing"))
    with pytest.raises(ToolError, match="Stale revision"):
        await call("resume", steps, expected_revision=1)
    result = await call("resume", steps, expected_revision=2)
    assert result["steps"][0]["idempotency_key"] != original
    assert result["current_step"] == "second"
    assert await call("submit", steps) == result
    assert client.generate_image.await_count == 2


async def test_failed_retry_keeps_unrelated_results_and_invalidates_dependents(batch):
    client, steps = batch
    call = endpoint(client)
    for action in ("submit", "resume", "resume"):
        await call(action, steps)
    store = BatchStore("work", "proj", "movie")
    record = store.load()
    record["steps"][0]["status"] = "failed"
    store.save(record)
    with pytest.raises(ToolError):
        await call("resolve", **decision("missing"))
    changed = [steps[0], steps[1], dict(steps[2], prompt="unrelated edit")]
    with pytest.raises(ToolError, match="Resolve"):
        await call("resume", changed, expected_revision=1)
    result = await call("resolve", **decision("retry"))
    assert [row["status"] for row in result["steps"]] == ["pending", "pending", "completed"]
    assert result["steps"][2] == record["steps"][2]
    await call("resume", steps)
    final = await call("resume", steps)
    assert [r["media_ids"] for r in final["steps"]] == [["a2"], ["b2"], ["c"]]
    assert client.generate_video.await_args.kwargs["start_frame"] == "a2"


@pytest.mark.parametrize("on_submit", [True, False])
async def test_sdk_terminal_failure_becomes_retryable_by_explicit_resolution(batch, on_submit):
    client, steps = batch
    call = endpoint(client)
    failure = GenerationError("render failed", details={"settled_media_ids": ["a"], "failed_media_ids": ["a"]})
    client.poll_media.side_effect = [failure] if on_submit else [[MediaItem("a", "proj", status="running")], failure]
    if not on_submit:
        await call("submit", steps)
    with pytest.raises(ToolError):
        await call("submit" if on_submit else "resume", steps)
    assert (await call("status"))["status"] == "failed"
    assert (await call("resume", steps))["status"] == "failed"
    assert (await call("resolve", **decision("retry")))["status"] == "pending"
    client.generate_image.assert_awaited_once()


async def test_orphaned_submitting_requires_explicit_resolution(batch):
    from gflow.mcp._batch import plan_steps, revise

    client, steps = batch
    call = endpoint(client)
    store = BatchStore("work", "proj", "movie")
    record = revise(plan_steps(steps), None)
    record["steps"][0].update(status="submitting", idempotency_key="lost")
    store.save(record)
    assert (await call("resolve", **decision("missing")))["revision"] == 2
    client.generate_image.assert_not_called()


async def test_registered_resolve_serializes_with_resume(batch):
    client, steps = batch
    server = create_server(profile="work", client_factory=lambda: client, restricted=True)
    args = dict(project_id="proj", batch_key="movie")
    client.generate_image.side_effect = GenerationError("unknown")
    with pytest.raises(ToolError):
        await server.call_tool("flow_batch_submit", {**args, "steps": steps})
    start, finish = asyncio.Event(), asyncio.Event()

    async def verify(mid):
        start.set()
        await finish.wait()
        return MediaItem(mid, "proj", media_type="image", image_url="ready")

    client.get_media = AsyncMock(side_effect=verify)
    params = {**args, **decision("found", media_ids=["a"])}
    task = asyncio.create_task(server.call_tool("flow_batch_resolve", params))
    await asyncio.wait_for(start.wait(), 3)
    try:
        with pytest.raises(ToolError, match="advancing"):
            await server.call_tool("flow_batch_resolve", {**args, **decision("missing")})
        with pytest.raises(ToolError, match="advancing"):
            await server.call_tool("flow_batch_resume", {**args, "steps": steps})
    finally:
        finish.set()
    result = await task
    assert result.structured_content["current_step"] == "second"
    client.generate_image.assert_awaited_once()
    client.generate_video.assert_not_called()


@pytest.mark.parametrize("raised", [True, False])
@pytest.mark.parametrize("all_failed", [True, False])
async def test_mixed_results_can_keep_success_without_repaying(batch, raised, all_failed):
    client, steps = batch
    steps = [dict(steps[0], count=2)]
    call = endpoint(client)
    good = MediaItem("a", "proj", media_type="image", image_url="ready")
    bad = MediaItem("b", "proj", status="failed")
    outputs = [MediaItem("a", "proj", status="failed") if all_failed else good, bad]
    client.generate_image.side_effect = [outputs]
    if raised:
        client.poll_media.side_effect = GenerationError("failure", details={
            "settled_media_ids": ["a", "b"], "failed_media_ids": ["a", "b"] if all_failed else ["b"],
            "completed_media_ids": [] if all_failed else ["a"],
        })
        with pytest.raises(ToolError):
            await call("submit", steps)
    else:
        client.poll_media.side_effect = [outputs]
        await call("submit", steps)
    state = await call("status")
    if all_failed:
        assert state["status"] == "failed"
        assert (await call("resolve", **decision("retry")))["status"] == "pending"
    else:
        assert state["status"] == "uncertain"
        assert state["steps"][0]["completed_media_ids"] == ["a"]
        assert state["steps"][0]["failed_media_ids"] == ["b"]
        with pytest.raises(ToolError):
            await call("resolve", **decision("retry"))
        client.get_media = AsyncMock(return_value=good)
        await call("resolve", **decision("found", media_ids=["a"], accept_partial=True))
        assert (await call("resume", steps))["status"] == "completed"
    client.generate_image.assert_awaited_once()


@pytest.mark.parametrize("member", [True, False])
async def test_missing_project_requires_membership(batch, member):
    from gflow.types import ProjectContents

    client, steps = batch
    call = endpoint(client)
    client.generate_image.side_effect = GenerationError("lost")
    with pytest.raises(ToolError):
        await call("submit", [dict(steps[0], count=2)])
    items = [MediaItem(i, None, media_type="image", image_url="ready") for i in ("a", "b")]
    client.get_media = AsyncMock(side_effect=items)
    client.get_project_contents = AsyncMock(return_value=ProjectContents(
        project_id="proj", media=items if member else items[:1],
    ))
    args = decision("found", media_ids=["a", "b"])
    if member:
        assert (await call("resolve", **args))["status"] == "completed"
    else:
        with pytest.raises(ToolError, match="membership"):
            await call("resolve", **args)
        assert (await call("status"))["revision"] == 1
    client.get_project_contents.assert_awaited_once_with("proj")


async def test_found_rejects_another_steps_media_before_network(batch):
    client, steps = batch
    call = endpoint(client)
    steps = [steps[0], steps[2]]
    await call("submit", steps)
    client.generate_image.side_effect = GenerationError("lost")
    with pytest.raises(ToolError):
        await call("resume", steps)
    with pytest.raises(ToolError, match="another step"):
        await call("resolve", step_id="third", expected_revision=1, action="found", media_ids=["a"])
    client.get_media.assert_not_called()


def quotes(client, *prices):
    from gflow.types import ModelVariant

    client.list_models = AsyncMock(side_effect=[
        [ModelVariant(key="BELUGA_THINKING_MED", family_id="x", family_title="x",
                      kind="image", credits_by_tier={1: price} if price is not None else {})]
        for price in prices
    ])
    client.get_credits = AsyncMock(return_value=MagicMock(service_tier=1))


async def test_budget_survives_restarts_repricing_and_revisions(batch):
    client, steps = batch
    steps = steps[::2]
    quotes(client, 3, 6, 4, 1)
    call = endpoint(client)
    first = await call("submit", steps, max_credits=7)
    assert first["budget"]["estimated_committed"] == 3
    assert client.generate_image.await_args.kwargs["max_credits"] == 3
    assert await call("submit", steps) == first
    call = endpoint(client)
    with pytest.raises(ToolError, match="budget"):
        await call("resume", steps)
    assert await call("status") == first
    done = await call("resume", steps)
    assert done["budget"]["estimated_committed"] == 7
    assert await call("resume", steps) == done
    steps[0]["prompt"] = "revised"
    with pytest.raises(ToolError, match="budget"):
        await call("resume", steps, expected_revision=1)
    assert len((await call("status"))["budget"]["entries"]) == 2
    assert client.generate_image.await_count == 2
    assert client.list_models.await_count == 4


async def test_budget_unknown_and_uncertain(batch):
    client, steps = batch
    quotes(client, None, 4, 4)
    call = endpoint(client)
    with pytest.raises(ToolError, match="price"):
        await call("submit", steps, max_credits=6)
    client.generate_image.assert_not_called()
    client.generate_image.side_effect = GenerationError("response lost")
    with pytest.raises(ToolError, match="reconcile"):
        await call("resume", steps)
    await call("resolve", **decision("missing"))
    with pytest.raises(ToolError, match="budget"):
        await endpoint(client)("resume", steps)
    client.generate_image.assert_awaited_once()


async def test_partial_does_not_refund_estimate(batch):
    client, steps = batch
    quotes(client, 3)
    call = endpoint(client)
    await call("submit", [dict(steps[0], count=2)], max_credits=6)
    client.get_media = AsyncMock(return_value=MediaItem("a", "proj", media_type="image", image_url="ready"))
    final = await call("resolve", **decision("found", media_ids=["a"], accept_partial=True))
    assert final["budget"]["estimated_committed"] == 6


async def test_budget_respects_per_call_cap_and_pause(batch, monkeypatch):
    client, steps = batch
    quotes(client, 2)
    monkeypatch.setenv("GFLOW_MAX_CREDITS", "1")
    call = endpoint(client)
    with pytest.raises(ToolError, match="budget"):
        await call("submit", steps, max_credits=9)
    with pytest.raises(ToolError, match="immutable"):
        await call("submit", steps, max_credits=10)
    PauseStore("work").record("risk")
    with pytest.raises(ToolError, match="RISK_CHALLENGED"):
        await call("resume", steps)
    client.list_models.assert_awaited_once()
    client.generate_image.assert_not_called()


async def test_budget_no_charge_rejection_and_free_recovery(batch):
    from gflow.exceptions import CreditCapExceededError

    client, steps = batch
    quotes(client, 3, 0)
    client.generate_image.side_effect = [
        CreditCapExceededError("quote changed"), [MediaItem("a", "proj", status="running")]
    ]
    call = endpoint(client)
    with pytest.raises(ToolError, match="quote changed"):
        await call("submit", steps, max_credits=3)
    assert (await call("status"))["budget"]["entries"] == []
    result = await call("resume", steps)
    assert result["budget"]["estimated_committed"] == 0
    assert client.generate_image.await_args.kwargs["max_credits"] == 0


async def test_cancel_reopen_keeps_jobs_and_blocks_future_work(batch):
    client, steps = batch
    call = endpoint(client)
    await call("submit", steps)
    client.poll_media.side_effect = None
    client.poll_media.return_value = [MediaItem("b", "proj", status="running")]
    running = await call("resume", steps)
    stopped = await call("cancel", expected_revision=1)
    assert stopped["status"] == "cancelled" and stopped["steps"] == running["steps"]
    again = endpoint(client)
    assert await again("resume", steps) == stopped
    assert await again("submit", steps) == stopped
    with pytest.raises(ToolError, match="revision"):
        await again("cancel", expected_revision=1, reopen=True)
    opened = await again("cancel", expected_revision=2, reopen=True)
    assert opened["status"] == "running" and opened["revision"] == 3
    client.poll_media.return_value = [MediaItem("b", "proj", media_type="video", video_url="ready")]
    assert (await again("resume", steps))["current_step"] == "third"
    client.generate_video.assert_awaited_once()
    client.generate_image.assert_awaited_once()


async def test_cancel_pending_and_profile_pause_are_independent(batch):
    client, steps = batch
    call = endpoint(client)
    await call("submit", steps)
    await call("cancel", expected_revision=1)
    assert (await call("resume", steps))["status"] == "cancelled"
    PauseStore("work").record("risk")
    await call("cancel", expected_revision=2, reopen=True)
    with pytest.raises(ToolError, match="RISK_CHALLENGED"):
        await call("resume", steps)
    client.generate_video.assert_not_called()


VIDEO_ID = "00000000-0000-0000-0000-000000000001"


async def test_frame_extend_edit_restart_and_revise(batch):
    client, _ = batch
    steps = [
        dict(step_id="still", op="frame_save", video_media_id=VIDEO_ID, at=1.5),
        dict(step_id="next", op="extend_video", model="omni", prompt="pan", duration=4,
             refs=["$still"], video_media_id=VIDEO_ID),
        dict(step_id="cut", op="edit_video", prompt="rain", video_media_id="$next",
             start_time_seconds=0, end_time_seconds=4),
    ]
    client.get_media = AsyncMock(side_effect=lambda mid: MediaItem(mid, "proj", media_type="video", video_url="ok"))
    client.save_video_frame = AsyncMock(return_value=MediaItem("still", "proj", media_type="image", image_url="ok"))
    client.extend_video = AsyncMock(return_value=[MediaItem("clip", "proj", status="running")])
    client.edit_video = AsyncMock(return_value=[MediaItem("cut", "proj", status="running")])
    assert (await endpoint(client)("submit", steps))["current_step"] == "next"
    client.save_video_frame.assert_awaited_once_with("proj", VIDEO_ID, timestamp_seconds=1.5, fetch_details=False)
    call = endpoint(client)
    assert (await call("resume", steps))["current_step"] == "cut"
    assert client.extend_video.await_args.kwargs["references"] == ["still"]
    assert client.extend_video.await_args.kwargs["duration_seconds"] == 4
    assert (await call("resume", steps))["status"] == "completed"
    assert client.edit_video.await_args.args[1] == "clip"
    assert client.edit_video.await_args.kwargs["end_time_seconds"] == 4
    steps[0]["at"] = 2
    revised = await call("resume", steps, expected_revision=1)
    assert [r["status"] for r in revised["steps"]] == ["completed", "pending", "pending"]


async def test_frame_lost_response_requires_resolution(batch):
    client, _ = batch
    steps = [dict(step_id="first", op="frame_save", video_media_id=VIDEO_ID)]
    client.get_media = AsyncMock(return_value=MediaItem(VIDEO_ID, "proj", media_type="video", video_url="ok"))
    client.save_video_frame = AsyncMock(side_effect=GenerationError("lost"))
    call = endpoint(client)
    with pytest.raises(ToolError, match="lost"):
        await call("submit", steps, max_credits=0)
    assert (await endpoint(client)("resume", steps))["status"] == "uncertain"
    client.get_media.return_value = MediaItem("a", "proj", media_type="image", image_url="ok")
    assert (await call("resolve", **decision("found", media_ids=["a"])))["status"] == "completed"
    client.save_video_frame.assert_awaited_once()


@pytest.mark.parametrize("source", ["local.mp4", "$first", "$missing", "https://example.org/video"])
async def test_invalid_video_source_rejects_entire_plan(batch, source):
    client, steps = batch
    with pytest.raises(ToolError, match="INVALID_INPUT"):
        await endpoint(client)("submit", [steps[0], dict(step_id="f", op="frame_save", video_media_id=source)])
    client.generate_image.assert_not_called()


async def test_foreign_video_rejected_before_generation(batch):
    client, _ = batch
    client.get_media = AsyncMock(return_value=MediaItem(VIDEO_ID, "other", media_type="video", video_url="ok"))
    with pytest.raises(ToolError, match="different project"):
        await endpoint(client)("submit", [dict(step_id="e", op="edit_video", video_media_id=VIDEO_ID, prompt="fog")])
    client.edit_video.assert_not_called()


async def test_capped_edit_uses_current_tier_key(batch):
    from gflow.types import ModelVariant

    client, _ = batch
    client.get_media = AsyncMock(return_value=MediaItem(VIDEO_ID, "proj", media_type="video", video_url="ready"))
    client.list_models = AsyncMock(return_value=[
        ModelVariant(key=key, family_id="x", family_title="x", kind="video", credits_by_tier={1: cost})
        for key, cost in [("macaron_cookie_edit", 1), ("macaron_cookie_edit_entry", 5)]
    ])
    client.get_credits = AsyncMock(return_value=MagicMock(service_tier=1))
    with pytest.raises(ToolError, match="budget"):
        await endpoint(client)("submit", [dict(step_id="e", op="edit_video", video_media_id=VIDEO_ID,
                                                prompt="fog")], max_credits=2)
    client.edit_video.assert_not_called()


async def test_batch_ids_do_not_resolve_to_local_files(batch, tmp_path, monkeypatch):
    from gflow._client.media import _MediaMixin
    from gflow.mcp.tools_batch import _arguments

    monkeypatch.chdir(tmp_path)
    (tmp_path / VIDEO_ID).write_bytes(b"local")
    args = _arguments(dict(op="extend_video", video_media_id=VIDEO_ID, refs=[VIDEO_ID]), [])
    client, _ = batch
    assert await _MediaMixin._ensure_video_media_id(client, "proj", args["video_media_id"]) == VIDEO_ID
    assert await _MediaMixin._ensure_media_id(client, "proj", args["reference_media_ids"][0]) == VIDEO_ID
    client.upload_image.assert_not_called()
    client.upload_video.assert_not_called()


async def test_restricted_mcp_restart_preserves_cancellation_and_budget(batch):
    from fastmcp import Client

    client, steps = batch
    client.close = AsyncMock()
    quotes(client, 3, 3)
    args = dict(project_id="proj", batch_key="movie")
    plan = dict(**args, steps=steps[::2])

    def connect():
        return Client(create_server(profile="work", client_factory=lambda: client, restricted=True))

    async with connect() as mcp:
        await mcp.call_tool("flow_batch_submit", dict(**plan, max_credits=6))
        await mcp.call_tool("flow_batch_cancel", dict(**args, expected_revision=1))
    async with connect() as mcp:
        stopped = await mcp.call_tool("flow_batch_resume", plan)
        assert stopped.structured_content["status"] == "cancelled"
        assert stopped.structured_content["budget"]["estimated_committed"] == 3
        await mcp.call_tool("flow_batch_cancel", dict(**args, expected_revision=2, reopen=True))
        client.generate_image.assert_awaited_once()
        done = await mcp.call_tool("flow_batch_resume", plan)
        assert done.structured_content["status"] == "completed"
        assert done.structured_content["budget"]["estimated_committed"] == 6
        await mcp.call_tool("flow_batch_resume", plan)
    assert client.generate_image.await_count == client.list_models.await_count == 2


async def test_cancelled_resume_only_collects_existing_work(batch):
    client, steps = batch
    steps = steps[::2]
    quotes(client, 3)
    client.poll_media.side_effect = [
        [MediaItem("a", "proj", status="running")],
        [MediaItem("a", "proj", image_url="done")],
    ]
    call = endpoint(client)
    await call("submit", steps, max_credits=3)
    stopped = await call("cancel", expected_revision=1)
    assert await call("submit", steps) == stopped
    assert client.poll_media.await_count == 1
    again = endpoint(client)
    result = await again("resume", steps)
    assert result["status"] == "cancelled" and result["current_step"] == "third"
    assert result["steps"][0]["media_ids"] == ["a"]
    assert result["budget"] == stopped["budget"]
    assert await again("resume", steps) == result
    assert client.poll_media.await_count == 2
    client.generate_image.assert_awaited_once()


async def test_cancel_last_running_step_releases_capacity(batch):
    client, steps = batch
    client.poll_media.side_effect = [
        [MediaItem("a", "proj", status="running")],
        [MediaItem("a", "proj", image_url="done")],
    ]
    server = create_server(profile="work", client_factory=lambda: client)
    args = dict(project_id="proj", batch_key="movie")
    submit = (await server.get_tool("flow_batch_submit")).fn
    cancel = (await server.get_tool("flow_batch_cancel")).fn
    resume = (await server.get_tool("flow_batch_resume")).fn
    status = (await server.get_tool("flow_scheduler_status")).fn
    await submit(**args, steps=steps[:1])
    await cancel(**args, expected_revision=1)
    assert (await status())["pending_outputs"] == 1
    settled = await resume(**args, steps=steps[:1])
    assert settled["steps"][0]["status"] == "completed"
    assert (await status())["pending_outputs"] == 0
    assert (await cancel(**args, expected_revision=2, reopen=True))["status"] == "completed"
    client.generate_image.assert_awaited_once()


async def test_frame_details_survive_read_error_delay_and_cancellation(batch):
    from gflow.exceptions import RpcError
    client, _ = batch
    steps = [dict(step_id="still", op="frame_save", video_media_id=VIDEO_ID)]
    client.get_media = AsyncMock(side_effect=[
        MediaItem(VIDEO_ID, "proj", media_type="video", video_url="source"),
        RpcError("detail unavailable"),
        MediaItem("still", "proj", media_type="image", status="running"),
        MediaItem("still", "proj", media_type="image", image_url="ready"),
    ])
    client.save_video_frame = AsyncMock(return_value=MediaItem("still", None))
    await endpoint(client)("submit", steps)
    assert (await endpoint(client)("status"))["steps"][0]["media_ids"] == ["still"]
    with pytest.raises(ToolError, match="detail unavailable"):
        await endpoint(client)("resume", steps)
    assert (await endpoint(client)("resume", steps))["status"] == "running"
    await endpoint(client)("cancel", expected_revision=1)
    done = await endpoint(client)("resume", steps)
    assert done["steps"][0]["status"] == "completed"
    client.save_video_frame.assert_awaited_once()
    assert client.get_media.await_count == 4


@pytest.mark.parametrize("bad", [
    MediaItem("other", "proj", media_type="image", image_url="x"),
    MediaItem("still", "foreign", media_type="image", image_url="x"),
    MediaItem("still", "proj", media_type="video", video_url="x"),
])
async def test_frame_mismatch_does_not_complete_or_repeat(batch, bad):
    client, _ = batch
    steps = [dict(step_id="still", op="frame_save", video_media_id=VIDEO_ID)]
    client.get_media = AsyncMock(side_effect=[MediaItem(VIDEO_ID, "proj", media_type="video", video_url="ok"), bad])
    client.save_video_frame = AsyncMock(return_value=MediaItem("still", "proj", media_type="image"))
    assert (await endpoint(client)("submit", steps))["status"] == "running"
    assert (await endpoint(client)("resume", steps))["status"] == "uncertain"
    client.save_video_frame.assert_awaited_once()


async def test_persistently_missing_link_remains_resolvable(batch):
    client, _ = batch
    steps = [dict(step_id="first", op="frame_save", video_media_id=VIDEO_ID)]
    frame = MediaItem("still", "proj", media_type="image")
    client.get_media = AsyncMock(side_effect=[
        MediaItem(VIDEO_ID, "proj", media_type="video", video_url="ok"), frame, frame, frame,
        MediaItem("still", "proj", media_type="image", image_url="ready"),
    ])
    client.save_video_frame = AsyncMock(return_value=frame)
    await endpoint(client)("submit", steps)
    for expected in ("running", "running", "uncertain"):
        assert (await endpoint(client)("resume", steps))["status"] == expected
    resolved = await endpoint(client)("resolve", **decision("found", media_ids=["still"]))
    assert resolved["status"] == "completed"
    client.save_video_frame.assert_awaited_once()


async def test_frame_sdk_can_checkpoint_before_reading_details():
    from gflow._client.media import _MediaMixin

    client = MagicMock()
    client.resolve_project_id = AsyncMock(return_value="proj")
    client._rpc.call = AsyncMock(return_value=[["still", "proj", None, None, None, []]])
    client.get_media = AsyncMock(side_effect=AssertionError("detail before checkpoint"))
    saved = await _MediaMixin.save_video_frame(client, "proj", VIDEO_ID, fetch_details=False)
    assert saved.id == "still"
    client.get_media.assert_not_called()
    client._rpc.call.assert_awaited_once()


async def test_plan_metrics_count_resolution_once_across_restart(batch, monkeypatch):
    from _stats_support import settled_report

    monkeypatch.setenv("GFLOW_STATS", "1")
    client, steps = batch
    steps = steps[:1]
    client.generate_image.side_effect = [GenerationError("lost"), [MediaItem("new", "proj")]]
    call = endpoint(client)
    with pytest.raises(ToolError):
        await call("submit", steps)
    assert settled_report("work")["workflows"]["mcp"]["incomplete"] == 1
    await call("resolve", **decision("missing"))
    again = endpoint(client)
    assert (await again("resume", steps))["status"] == "completed"
    await again("submit", steps)
    await again("status")
    data = settled_report("work")["workflows"]["mcp"]
    assert data["observed"] == data["started"] == data["explicit_resolutions"] == 1
    assert data["completion_rate"] == 1 and data["unassisted_proxy_rate"] == 0
    assert "movie" not in json.dumps(data)


async def test_metrics_separate_legacy_plans_and_clean_resume(batch, monkeypatch):
    from _stats_support import settled_report

    client, steps = batch
    call = endpoint(client)
    await call("submit", steps)
    monkeypatch.setenv("GFLOW_STATS", "1")
    await call("resume", steps)
    data = settled_report("work")["workflows"]["mcp"]
    assert data["missing_start"] == 1 and data["completion_rate"] is None
    server = create_server(profile="work", client_factory=lambda: client)
    params = dict(project_id="proj", batch_key="next", steps=steps[:2])
    await (await server.get_tool("flow_batch_submit")).fn(**params)
    await (await server.get_tool("flow_batch_resume")).fn(**params)
    data = settled_report("work")["workflows"]["mcp"]
    assert data["observed"] == 2 and data["started"] == 1
    assert data["completion_rate"] == data["unassisted_proxy_rate"] == 1


async def test_retired_tail_does_not_block_recovery_of_prior_job(batch, monkeypatch):
    from datetime import date
    from gflow import _model_policy

    client, steps = batch
    steps[2]["model"] = "pro"
    call = endpoint(client)
    monkeypatch.setattr(_model_policy, "_utc_today", lambda: date(2026, 12, 21))
    await call("submit", steps)
    client.poll_media.side_effect = [
        [MediaItem("b", "proj", status="running")],
        [MediaItem("b", "proj", image_url="ready")],
    ]
    assert (await call("resume", steps))["status"] == "running"
    monkeypatch.setattr(_model_policy, "_utc_today", lambda: date(2026, 12, 22))
    assert (await call("resume", steps))["current_step"] == "third"
    with pytest.raises(ToolError, match="retired") as error:
        await call("resume", steps)
    assert json.loads(str(error.value))["error"]["charged"] == "no"
    client.generate_image.assert_awaited_once()
    client.generate_video.assert_awaited_once()


async def test_legacy_high_resolution_job_can_finish_but_not_repeat(batch, monkeypatch):
    from gflow import _validate
    client, steps = batch
    steps[1]["resolution"] = "1080p"
    call = endpoint(client)
    with monkeypatch.context() as historical:
        historical.setattr(_validate, "_check_delivery", lambda *args: None)
        await call("submit", steps)
        client.poll_media.side_effect = [
            [MediaItem("b", "proj", status="running")],
            [MediaItem("b", "proj", image_url="ready")],
        ]
        assert (await call("resume", steps))["status"] == "running"
    assert (await call("resume", steps))["current_step"] == "third"
    client.generate_video.assert_awaited_once()
    steps[1]["prompt"] = "different"
    with pytest.raises(ToolError, match="incompatible"):
        await call("resume", steps)
    client.generate_video.assert_awaited_once()
