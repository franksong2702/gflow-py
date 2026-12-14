"""Cross-entry acceptance using real Click, MCP tools and a fake SDK only."""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner
from fastmcp.exceptions import ToolError

from gflow._batch import BatchStore
from gflow._batch_lock import exclusive
from gflow._mcp_pause import PauseStore
from gflow.cli.main import CliState, cli
from gflow.exceptions import GenerationError, ValidationError
from gflow.mcp.server import create_server
from gflow.types import MediaItem, ModelVariant


def ready(mid):
    return MediaItem(mid, "proj", media_type="image", image_url="fake")


@pytest.fixture
def plan(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "isolated"))
    monkeypatch.delenv("GFLOW_MAX_CREDITS", raising=False)
    fake = MagicMock()
    fake.__aenter__.return_value = fake
    fake.generate_image = AsyncMock(return_value=[MediaItem("first", "proj", status="running")])
    fake.generate_video = AsyncMock(return_value=[MediaItem("second", "proj", status="running")])
    fake.poll_media = AsyncMock(return_value=[ready("first")])
    fake.get_media = AsyncMock(side_effect=ready)
    fake.list_models = AsyncMock(return_value=[
        ModelVariant(key="BELUGA_THINKING_MED", family_id="x", family_title="x", kind="image", credits_by_tier={1: 3})
    ])
    fake.get_credits = AsyncMock(return_value=MagicMock(service_tier=1))
    monkeypatch.setattr(CliState, "make_client", lambda self: fake)
    path = tmp_path / "shots.json"
    manifest = dict(batch_key="episode", project_id="proj", steps=[
        dict(step_id="a", op="generate_image", prompt="secret"),
        dict(step_id="b", op="generate_video", start_frame="$a", prompt="motion")
    ])

    def invoke(*args, command="batch", ok=True):
        path.write_text(json.dumps(manifest))
        result = CliRunner().invoke(cli, ["--json", "-p", "work", command, str(path), *args])
        assert (result.exit_code == 0) == ok, (result.output, result.exception)
        if result.exit_code == 130:
            return {}
        data = json.loads(result.output)
        assert data.get("error_code") != "INTERNAL", data
        return data

    async def tool(operation, **kwargs):
        server = create_server(profile="work", client_factory=lambda: fake)
        if operation in ("submit", "resume"):
            kwargs["steps"] = manifest["steps"]
        fn = (await server.get_tool("flow_batch_" + operation)).fn
        return await fn(project_id="proj", batch_key="episode", **kwargs)

    return fake, manifest, invoke, tool, BatchStore("work", "proj", "episode")


def test_cli_submit_mcp_poll_cli_advance(plan, tmp_path):
    fake, manifest, call, tool, store = plan
    first = call()
    assert first["status"] == "running"
    assert not (tmp_path / "shots.json.state.json").exists()
    assert "secret" not in store.path.read_text()
    assert asyncio.run(tool("submit")) == first == call()
    second = asyncio.run(tool("resume"))
    assert second["current_step"] == "b" and second == call(command="batch-status")
    fake.poll_media.assert_awaited_once_with(["first"], wait=False)
    assert call("--resume")["status"] == "running"
    assert fake.generate_video.await_args.kwargs["start_frame"] == "first"
    fake.poll_media.return_value = [ready("second")]
    assert asyncio.run(tool("resume"))["status"] == "completed"
    manifest["steps"][1]["prompt"] = "updated"
    call("--resume", ok=False)
    call("--resume", "--expected-revision", "2", ok=False)
    revised = call("--resume", "--expected-revision", "1")
    assert revised["revision"] == 2
    fake.generate_image.assert_awaited_once()
    assert fake.generate_video.await_count == 2


def test_mcp_submit_cli_poll_and_cancel(plan):
    fake, _, call, tool, _ = plan
    fake.poll_media.return_value = [MediaItem("first", "proj", status="running")]
    assert asyncio.run(tool("submit"))["status"] == "running"
    asyncio.run(tool("cancel", expected_revision=1))
    fake.poll_media.return_value = [ready("first")]
    cancelled = call("--resume")
    assert cancelled["status"] == "cancelled" and cancelled["current_step"] == "b"
    assert call("--resume") == cancelled
    fake.generate_video.assert_not_called()
    fake.generate_image.assert_awaited_once()
    assert fake.poll_media.await_count == 2


def test_named_resume_missing_or_locked_never_submits(plan):
    fake, _, call, tool, store = plan
    call("--resume", ok=False)
    call("--no-resume", ok=False)
    with exclusive(store.path):
        call(ok=False)
        with pytest.raises(ToolError, match="advancing"):
            asyncio.run(tool("submit"))
    fake.generate_image.assert_not_called()
    assert not store.path.exists()


def test_existing_sidecar_cannot_be_bypassed_by_adding_key(plan, tmp_path):
    fake, _, call, _, _ = plan
    (tmp_path / "shots.json.state.json").write_text("{}")
    call(ok=False)
    fake.generate_image.assert_not_called()


@pytest.mark.parametrize("named", [False, True])
def test_budget_held_across_ambiguity_and_explicit_resolution(plan, named):
    fake, manifest, call, tool, _ = plan
    if not named:
        del manifest["batch_key"]
    manifest.update(max_credits=5, steps=manifest["steps"][:1])
    fake.generate_image.side_effect = GenerationError("lost")
    call(ok=False)
    info = call(command="batch-status")
    assert info["status"] == "uncertain" and info["budget"]["estimated_committed"] == 3
    assert fake.generate_image.await_args.kwargs["max_credits"] == 3
    call("--step", "a", "--expected-revision", str(info["revision"]), "--action", "missing", command="batch-resolve")
    if named:
        with pytest.raises(ToolError, match="remaining"):
            asyncio.run(tool("resume"))
    call("--resume", ok=False)
    manifest["max_credits"] = 10
    call("--resume", ok=False)
    del manifest["max_credits"]
    call("--resume", ok=False)
    fake.generate_image.assert_awaited_once()
    assert call(command="batch-status")["budget"]["estimated_committed"] == 3


@pytest.mark.parametrize("named", [False, True])
def test_budget_never_dispatches_unknown_price_and_refunds_proven_rejection(plan, named):
    fake, manifest, call, _, _ = plan
    if not named:
        del manifest["batch_key"]
    manifest.update(max_credits=3, steps=manifest["steps"][:1])
    fake.generate_image.side_effect = ValidationError("no charge")
    call(ok=False)
    assert call(command="batch-status")["budget"]["estimated_committed"] == 0
    fake.list_models.return_value[0].credits_by_tier.clear()
    call("--resume", ok=False)
    fake.generate_image.assert_awaited_once()


def test_interrupted_cli_submission_must_be_reconciled(plan):
    fake, _, call, tool, _ = plan
    fake.generate_image.side_effect = KeyboardInterrupt()
    call(ok=False)
    assert call(command="batch-status")["status"] == "submitting"
    with pytest.raises(ToolError, match="durable job"):
        asyncio.run(tool("resume"))
    info = asyncio.run(tool("resolve", step_id="a", expected_revision=1, action="found", media_ids=["first"]))
    assert info["current_step"] == "b"
    fake.generate_image.assert_awaited_once()
    fake.generate_video.assert_not_called()


def test_mcp_orphan_requires_mcp_job_lookup(plan):
    fake, _, call, _, store = plan
    call()
    doc = store.load()
    doc["steps"][0].update(status="submitting", transport="mcp", media_ids=[])
    store.save(doc)
    call("--step", "a", "--expected-revision", "1", "--action", "missing", command="batch-resolve", ok=False)
    assert store.load() == doc
    fake.generate_image.assert_awaited_once()


def test_paused_cli_does_not_dispatch(plan):
    fake, _, call, _, _ = plan
    PauseStore("work").record("risk")
    call(ok=False)
    fake.generate_image.assert_not_called()
    fake.list_models.assert_not_called()


def test_file_poll_interruption_saves_all_ids_before_wait(plan):
    fake, manifest, call, _, _ = plan
    del manifest["batch_key"]
    manifest["steps"] = [dict(manifest["steps"][0], count=2)]
    fake.generate_image.return_value = [MediaItem(mid, "proj", status="running") for mid in ("x", "y")]
    fake.poll_media.side_effect = [KeyboardInterrupt(), [ready("y"), ready("x")]]
    call(ok=False)
    info = call(command="batch-status")
    assert info["media_ids"] == ["x", "y"] and info["status"] == "running"
    result = call("--resume")
    assert [m["id"] for m in result["results"][0]["items"]] == ["x", "y"]
    assert call("--resume")["skipped_count"] == 1
    fake.generate_image.assert_awaited_once()
    assert fake.poll_media.await_count == 2


def test_same_mcp_process_reclaims_its_slot_after_cli_poll(plan, monkeypatch):
    fake, manifest, call, _, _ = plan
    monkeypatch.setenv("GFLOW_MCP_MAX_PENDING_OUTPUTS", "1")
    server = create_server(profile="work", client_factory=lambda: fake)

    async def invoke(name):
        tool = await server.get_tool("flow_batch_" + name)
        return await tool.fn(project_id="proj", batch_key="episode", steps=manifest["steps"])

    fake.poll_media.side_effect = [[MediaItem("first", "proj", status="running")], [ready("first")], [ready("second")]]
    assert asyncio.run(invoke("submit"))["status"] == "running"
    assert call("--resume")["current_step"] == "b"
    assert asyncio.run(invoke("resume"))["status"] == "completed"
    fake.generate_image.assert_awaited_once()
    fake.generate_video.assert_awaited_once()


def test_named_offline_plan_rejects_file_options_without_opening_session(plan, monkeypatch):
    fake, manifest, call, _, store = plan
    monkeypatch.setattr(CliState, "make_client", lambda self: pytest.fail("opened client"))
    assert call("--dry-run", "--offline")["ok"]
    manifest["steps"][0]["output"] = "local.png"
    call("--dry-run", "--offline", ok=False)
    call(ok=False)
    assert not store.path.exists()
    fake.list_models.assert_not_called()


def test_tampered_file_budget_stops_before_generation(plan, tmp_path):
    fake, manifest, call, _, _ = plan
    del manifest["batch_key"]
    manifest.update(max_credits=3, steps=manifest["steps"][:1])
    assert call()["status"] == "completed"
    path = tmp_path / "shots.json.state.json"
    data = json.loads(path.read_text())
    data["budget"]["estimated_committed"] = 0
    path.write_text(json.dumps(data))
    manifest["steps"][0]["prompt"] = "change"
    assert call(ok=False)["error"]["next_action"] == "reconcile"
    fake.generate_image.assert_awaited_once()
    fake.list_models.assert_awaited_once()


def test_file_running_order_and_no_poll_before_resume(plan):
    fake, manifest, call, _, _ = plan
    del manifest["batch_key"]
    manifest["steps"] = [dict(manifest["steps"][0], wait=False)]
    assert call()["status"] == "running"
    fake.poll_media.assert_not_called()
    assert call("--resume")["status"] == "completed"
    fake.generate_image.assert_awaited_once()
    fake.poll_media.assert_awaited_once_with(["first"], wait=False)


def test_cli_found_after_mcp_uncertain_updates_shared_revision(plan):
    fake, _, call, tool, _ = plan
    fake.generate_image.side_effect = GenerationError("lost")
    with pytest.raises(ToolError):
        asyncio.run(tool("submit"))
    before = call(command="batch-status")
    assert before["status"] == "uncertain"
    result = call("--step", "a", "--expected-revision", "1", "--action", "found", "--media-id", "first",
                  command="batch-resolve")
    assert result["revision"] == 2 and result == asyncio.run(tool("status"))
    assert result["current_step"] == "b"
    fake.generate_image.assert_awaited_once()
    fake.generate_video.assert_not_called()


def test_cross_entry_budget_and_omitted_cap(plan):
    fake, manifest, call, tool, _ = plan
    manifest["steps"][1] = dict(step_id="b", op="generate_image", prompt="another")
    first = asyncio.run(tool("submit", max_credits=5))
    assert first["budget"]["estimated_committed"] == 3
    assert call("--resume", ok=False)["error_code"] == "INVALID_INPUT"
    fake.generate_image.assert_awaited_once()
    assert call(command="batch-status")["budget"] == first["budget"]


def test_file_frame_is_saved_once_when_detail_is_delayed(plan):
    fake, manifest, call, _, _ = plan
    del manifest["batch_key"]
    manifest["steps"] = [dict(step_id="frame", op="frame_save", video_media_id="v", at=1)]
    fake.save_video_frame = AsyncMock(return_value=MediaItem("still", None))
    assert call()["status"] == "running"
    assert call("--resume")["status"] == "completed"
    assert call("--resume")["skipped_count"] == 1
    fake.save_video_frame.assert_awaited_once()
    fake.get_media.assert_awaited_once_with("still")


def test_foreign_result_during_poll_is_never_adopted(plan):
    fake, _, call, _, _ = plan
    call()
    fake.poll_media.return_value = [ready("someone-else")]
    row = call("--resume")["steps"][0]
    assert row["media_ids"] == ["first"] and row["status"] == "uncertain"
    fake.generate_image.assert_awaited_once()


def test_cli_cancel_and_reopen_are_local_and_revision_checked(plan):
    fake, _, call, tool, _ = plan
    call()
    fake.__aenter__.assert_awaited_once()
    assert call("--expected-revision", "1", command="batch-cancel")["status"] == "cancelled"
    assert asyncio.run(tool("status"))["revision"] == 2
    call("--expected-revision", "1", "--reopen", command="batch-cancel", ok=False)
    result = call("--expected-revision", "2", "--reopen", command="batch-cancel")
    assert result["status"] == "running" and result["revision"] == 3
    fake.__aenter__.assert_awaited_once()
    fake.generate_image.assert_awaited_once()
    fake.poll_media.assert_not_called()


def test_file_retired_model_can_poll_saved_ids_but_cannot_submit(plan, monkeypatch):
    from datetime import date
    from gflow import _model_policy

    fake, manifest, call, _, _ = plan
    del manifest["batch_key"]
    manifest["steps"] = [dict(manifest["steps"][0], model="pro", wait=False)]
    monkeypatch.setattr(_model_policy, "_utc_today", lambda: date(2026, 12, 21))
    assert call()["status"] == "running"
    monkeypatch.setattr(_model_policy, "_utc_today", lambda: date(2026, 12, 22))
    assert call("--resume")["status"] == "completed"
    call("--no-resume", ok=False)
    fake.generate_image.assert_awaited_once()
    fake.poll_media.assert_awaited_once_with(["first"], wait=False)


@pytest.mark.parametrize("named", [True, False])
def test_reconcile_signal_keeps_reservation_even_with_no_charge_flag(plan, named):
    fake, manifest, call, _, _ = plan
    if not named:
        del manifest["batch_key"]
    manifest.update(max_credits=6, steps=manifest["steps"][:1])
    fake.generate_image.side_effect = GenerationError("check media", charged="no", next_action="reconcile")
    call(ok=False)
    info = call(command="batch-status")
    assert info["status"] == "uncertain"
    assert info["budget"]["estimated_committed"] == 3
    call("--resume", ok=named)
    fake.generate_image.assert_awaited_once()


@pytest.mark.parametrize("cap", [5, 6])
def test_file_video_edit_refuses_unverified_price(plan, cap):
    fake, manifest, call, _, _ = plan
    del manifest["batch_key"]
    manifest.update(max_credits=cap, steps=[dict(op="edit_video", video_media_id="old", prompt="edit", count=2)])
    fake.list_models.return_value = [
        ModelVariant(key="macaron_cookie_edit_entry", family_id="x", family_title="x",
                     kind="video", credits_by_tier={1: 3})]
    fake.edit_video = AsyncMock(return_value=[ready("one"), ready("two")])
    call(ok=False)
    fake.edit_video.assert_not_awaited()
    assert "budget" not in call(command="batch-status")


def test_file_extend_preserves_legacy_video_media_id(plan):
    fake, manifest, call, _, _ = plan
    del manifest["batch_key"]
    manifest["steps"] = [dict(op="extend", prompt="continue", video="other", video_media_id="original")]
    fake.extend_video = AsyncMock(return_value=[ready("out")])
    call()
    assert fake.extend_video.await_args.args[1] == "original"


def test_ambiguous_video_source_rejected_before_any_file_batch_spend(plan):
    fake, manifest, call, _, _ = plan
    del manifest["batch_key"]
    manifest["steps"][1].pop("start_frame")
    manifest["steps"][1]["image"] = "$a"
    assert not call("--dry-run", "--offline", ok=False)["ok"]
    call(ok=False)
    fake.generate_image.assert_not_awaited()
    fake.generate_video.assert_not_awaited()


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("env", [False, True])
def test_unpriced_edit_tail_stops_before_first_write(plan, monkeypatch, named, env):
    fake, manifest, call, _, _ = plan
    if not named:
        del manifest["batch_key"]
    if env:
        monkeypatch.setenv("GFLOW_MAX_CREDITS", "100")
    else:
        manifest["max_credits"] = 100
    manifest["steps"].append(dict(step_id="e", op="edit_video", video_media_id="$b", prompt="edit"))
    call(ok=False)
    fake.generate_image.assert_not_called()
    fake.generate_video.assert_not_called()


def test_unpriced_tail_allows_prior_poll_only(plan):
    fake, manifest, call, _, _ = plan
    del manifest["batch_key"]
    manifest.update(max_credits=9, steps=[dict(manifest["steps"][0], wait=False)])
    assert call()["status"] == "running"
    manifest["steps"].extend([
        dict(op="generate_video", prompt="move"),
        dict(op="edit", video_media_id="old", prompt="edit"),
    ])
    call("--resume", ok=False)
    fake.poll_media.assert_awaited_once_with(["first"], wait=False)
    fake.generate_image.assert_awaited_once()
    fake.generate_video.assert_not_called()
    assert call(command="batch-status")["budget"]["estimated_committed"] == 3


@pytest.mark.parametrize("op", ["extend", "extend_video"])
def test_short_extension_unknown_plan_blocks_file_reservation(plan, op):
    fake, manifest, call, _, _ = plan
    del manifest["batch_key"]
    manifest.update(max_credits=30, steps=[
        dict(op=op, video_media_id="original", prompt="continue", duration=3)])
    fake.list_models.return_value = [
        ModelVariant("macaron_cookie_extend_3s", "x", "x", "video", enabled=True, credits_by_tier={1: 3})]
    fake.get_credits.return_value = MagicMock(service_tier=1, paygate_tier=None)
    fake.extend_video = AsyncMock()
    result = call(ok=False)
    assert "subscription" in json.dumps(result)
    fake.extend_video.assert_not_called()


@pytest.mark.parametrize("settings", [
    dict(model="omni", duration=16),
    dict(model="omni", duration=2),
    dict(model="fast", duration=4),
    dict(model="quality", duration_seconds=6),
    dict(model="omni", duration=11, start_frame="$a", end_frame="last"),
    dict(model="macaron_cookie_i2v_fl_11s", duration=11, start_frame="$a", end_frame="last"),
    dict(op="extend", model="omni", video_media_id="clip", duration=11),
    dict(op="extend_video", model="omni", video_media_id="clip", duration=2),
])
def test_invalid_duration_stops_file_before_any_spend(plan, settings):
    fake, manifest, call, _, _ = plan
    del manifest["batch_key"]
    manifest["steps"][1] = {"op": "generate_video", "prompt": "motion", **settings}
    result = call(ok=False)
    fake.generate_image.assert_not_called()
    fake.generate_video.assert_not_called()
    fake.extend_video.assert_not_called()
    assert result["error_code"] == "INVALID_INPUT" and "Step #1" in result["error"]["message"]


def test_duration_guard_recovers_running_then_reuses_completed(plan):
    fake, manifest, call, _, _ = plan
    del manifest["batch_key"]
    manifest.update(max_credits=9, steps=[dict(manifest["steps"][0], wait=False)])
    assert call()["status"] == "running"
    manifest["steps"].append(dict(op="generate_video", model="fast", prompt="motion", duration=4))
    for _ in range(2):
        assert "Step #1" in call("--resume", ok=False)["error"]["message"]
    fake.poll_media.assert_awaited_once_with(["first"], wait=False)
    fake.generate_image.assert_awaited_once()
    fake.generate_video.assert_not_called()
    assert call(command="batch-status")["budget"]["estimated_committed"] == 3


def test_cli_approved_still_price_is_checked_by_mcp(plan):
    fake, manifest, call, tool, _ = plan
    manifest["steps"] = manifest["steps"][:1]
    model = fake.list_models.return_value[0]
    from dataclasses import replace
    fake.list_models.return_value[0] = replace(model, enabled=True)
    step = manifest["steps"][0]
    step["expected_quote"] = call("--dry-run")["steps"][0]["quote_id"]
    assert step["expected_quote"]
    model.credits_by_tier[1] = 4
    with pytest.raises(ToolError, match="catalog"):
        asyncio.run(tool("submit"))
    fake.generate_image.assert_not_awaited()
    model.credits_by_tier[1] = 3
    assert asyncio.run(tool("resume"))["status"] == "completed"
    assert fake.generate_image.await_args.kwargs["max_credits"] == 3
