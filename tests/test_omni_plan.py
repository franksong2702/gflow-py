"""Plan checks use synthetic account data. No live submissions or browser."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gflow._proto import RPC_CREDITS
from gflow.client import FlowClient
from gflow.exceptions import RiskChallengedError, RpcError, ValidationError
from gflow.mcp._batch import plan_steps
from gflow.preflight import preflight_steps, preflight_with_client
from gflow.types import AccountCredits, ModelVariant


def shot(seconds, **kwargs):
    return dict(op="generate_video", step_id="clip", prompt="move", duration=seconds, **kwargs)


def variant(key):
    return ModelVariant(key, "omni", "Omni", "video", enabled=True, credits_by_tier={1: 9, 2: 7})


@pytest.mark.parametrize("inputs", [{}, {"start_frame": "frame"}, {"refs": ["frame"]}])
@pytest.mark.parametrize("tier,limit", [(1, 15), (2, 10), (99, 10), (0, 10)])
def test_tier_boundaries(inputs, tier, limit):
    for seconds in [2, 3, 10, 11, 15, 16]:
        report = preflight_steps([shot(seconds, **inputs)], service_tier=tier, paygate_tier=2)
        assert report["ok"] == (3 <= seconds <= limit)
        if limit == 10 and seconds in (11, 15):
            assert "10s" in report["steps"][0]["errors"][0]["message"]


def test_paid_plan_still_respects_short_modes():
    for step in [shot(11, start_frame="a", end_frame="b"),
                 dict(op="extend_video", video_media_id="clip", duration=11, prompt="go"),
                 shot(4, model="macaron_cookie_i2v_fl_11s")]:
        assert not preflight_steps([step], service_tier=1, paygate_tier=2)["ok"]


def test_offline_is_conditional_and_preserves_mcp_planning():
    steps = [shot(15)]
    row = preflight_steps(steps)["steps"][0]
    assert row["ok"] and row["requires_paid_plan"] and "paid" in row["warnings"][0]
    assert plan_steps(steps)[0]["status"] == "pending"


@pytest.mark.parametrize("tier,allowed", [(1, True), (None, False), (2, False), (999, False)])
async def test_online_estimate_requires_entitlement_even_with_enabled_key(tier, allowed):
    key = "macaron_cookie_t2v_15s"
    account = SimpleNamespace(list_models=AsyncMock(return_value=[variant(key)]),
                              get_credits=AsyncMock(return_value=AccountCredits(100, 100, service_tier=tier, paygate_tier=2)))
    report = await preflight_with_client(account, [shot(15)])
    assert report["ok"] is allowed
    assert report["steps"][0]["estimated_credits"] == (9 if allowed else None)
    account.get_credits.assert_awaited_once()


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.delenv("GFLOW_MAX_CREDITS", raising=False)
    rpc = MagicMock()
    rpc.call = AsyncMock(return_value=[100, 1])
    c = FlowClient(rpc, storage_state_path=tmp_path / "unused")
    c._cached_models = [variant(k) for k in (
        "macaron_cookie_i2v_11s", "macaron_cookie_t2v_10s", "macaron_cookie_t2v_15s",
        "macaron_cookie_edit", "macaron_cookie_r2v_15s_360p_portrait",
    )]
    c._cached_model_keys = {"video": {v.key for v in c._cached_models}}
    c._ensure_media_id = AsyncMock(side_effect=AssertionError("unexpected upload"))
    c.upload_video = AsyncMock(side_effect=AssertionError("unexpected video upload"))
    c._call_guarded = AsyncMock(return_value=[[["id", "project", "workflow"]]])
    return c


PID = "11111111-2222-3333-4444-555555555555"


async def test_short_no_extra_read_paid_long_reuses_tier(client):
    await client.generate_video(PID, "move", duration_seconds=10, wait=False)
    client._rpc.call.assert_not_awaited()
    client._rpc.call.return_value = [100, 1, 2]
    await client.generate_video(PID, "move", duration_seconds=15, wait=False)
    await client.generate_video(PID, "move", duration_seconds=15, wait=False)
    client._rpc.call.assert_awaited_once_with(RPC_CREDITS, [])
    assert client._call_guarded.await_count == 3


@pytest.mark.parametrize("tier", [1, None, 0, 77])
async def test_long_stops_before_upload_and_submission(client, tier):
    client._rpc.call.return_value = [100, tier]
    with pytest.raises(ValidationError, match="10s") as error:
        await client.generate_video(PID, "move", duration_seconds=11, start_frame="local.png")
    assert error.value.charged == "no"
    client._ensure_media_id.assert_not_called()
    client._call_guarded.assert_not_called()


async def test_encoded_duration_cannot_be_hidden_by_short_argument(client):
    raw = "macaron_cookie_r2v_15s_360p_portrait"
    assert not preflight_steps([shot(4, model=raw)], service_tier=1)["ok"]
    with pytest.raises(ValidationError, match="does not match"):
        await client.generate_video(PID, "move", model=raw, duration_seconds=4)
    client._call_guarded.assert_not_called()


async def test_refresh_losing_tier_clears_previous_access(client):
    client._cached_service_tier = 1
    client._cached_paygate_tier = 2
    client._rpc.call.return_value = [100]
    await client.get_credits()
    with pytest.raises(ValidationError, match="Unverified"):
        await client.generate_video(PID, "move", duration_seconds=15)
    client._call_guarded.assert_not_called()


@pytest.mark.parametrize("error", [RiskChallengedError, RpcError])
async def test_failed_tier_lookup_stops(client, error):
    client._rpc.call.side_effect = error("stop")
    with pytest.raises(error):
        await client.generate_video(PID, "move", duration_seconds=15)
    client._rpc.call.assert_awaited_once()
    client._call_guarded.assert_not_called()


async def test_edit_uses_span_before_upload_even_when_entry_key_missing(client, tmp_path):
    clip = tmp_path / "source.mp4"
    clip.write_bytes(b"test")
    step = dict(op="edit_video", video_media_id="id", prompt="light", start_time_seconds=5, end_time_seconds=16)
    for tier, allowed in [(1, False), (2, True)]:
        report = preflight_steps([step], service_tier=1, paygate_tier=tier, valid_keys=client._cached_model_keys)
        assert report["ok"] is allowed
    with pytest.raises(ValidationError, match="10s"):
        await client.edit_video(PID, clip, "light", start_time_seconds=5, end_time_seconds=16)
    client.upload_video.assert_not_called()
    client._call_guarded.assert_not_called()


def test_capability_limits_without_account_read():
    from gflow.capabilities import capabilities

    rows = capabilities("video")["capabilities"]
    for row in rows:
        if row["model"] == "omni" and row["mode"] in {"TEXT", "START_FRAME", "REFERENCES", "EDIT_VIDEO"}:
            assert row["implemented"]["max_seconds_by_plan"] == {"free": 10, "unknown": 10, "paid": 15}


async def test_implicit_edit_has_an_upper_bound_even_if_source_duration_unknown(client):
    client.get_media = AsyncMock(return_value=None)
    await client.edit_video(PID, "clip", "light", start_time_seconds=2, wait=False)
    build = client._call_guarded.await_args.args[2]
    _, payload = build("test")
    assert payload[0][0][0][6] == [12]


async def test_mcp_uncapped_batch_free_account_does_not_submit(client):
    from fastmcp.exceptions import ToolError
    from gflow.mcp.server import create_server

    client._rpc.bootstrap = AsyncMock()
    client._rpc.close = AsyncMock()
    server = create_server(client_factory=lambda: client, restricted=True)
    args = dict(project_id=PID, batch_key="long", steps=[shot(15)])
    with pytest.raises(ToolError, match="10s"):
        await server.call_tool("flow_batch_submit", args)
    client._call_guarded.assert_not_called()
    client._rpc.call.assert_awaited_once_with(RPC_CREDITS, [])


async def test_failed_online_preflight_never_treats_unavailable_catalog_as_offline():
    account = SimpleNamespace(list_models=AsyncMock(side_effect=RpcError("offline")))
    result = await preflight_with_client(account, [shot(11)])
    assert not result["ok"] and result["catalog_error"]
    assert "10s" in result["steps"][0]["errors"][0]["message"]


@pytest.mark.parametrize("raw", [[100, 1], [100, 1, 1], [100, True, 2], [100, 2, 2], [100, 2]])
async def test_changed_or_incomplete_pair_revokes_access(client, raw):
    client._rpc.call.return_value = [100, 1, 2]
    await client.get_credits()
    client._rpc.call.return_value = raw
    await client.get_credits()
    with pytest.raises(ValidationError, match="10s"):
        await client.generate_video(PID, "move", duration_seconds=15)
    client._call_guarded.assert_not_called()


async def test_batch_reserves_service_price_for_verified_pair(client):
    from contextlib import nullcontext
    from gflow.mcp._batch_budget import configure, reserve

    client.list_models = AsyncMock(return_value=client._cached_models)
    client._rpc.call.return_value = [100, 1, 2]
    ctx = SimpleNamespace(manager=SimpleNamespace(get=AsyncMock(return_value=client)),
                          scheduler=SimpleNamespace(mutation=MagicMock(return_value=nullcontext())))
    record = {"revision": 1}
    configure(record, 9, new=True)
    row = dict(count=1, step_id="clip")
    assert await reserve(ctx, record, row, [shot(15)], 0) == 9
    assert record["budget"]["estimated_committed"] == 9
    client._call_guarded.assert_not_called()


def test_verified_edit_prefers_standard_but_never_exceeds_entry_limit():
    step = dict(op="edit_video", video_media_id="id", prompt="light", end_time_seconds=15)
    keys = {"video": {"macaron_cookie_edit_entry", "macaron_cookie_edit"}}
    report = preflight_steps([step], service_tier=1, paygate_tier=2, valid_keys=keys)
    assert report["ok"] and report["steps"][0]["model_key"] == "macaron_cookie_edit"
    keys["video"].remove("macaron_cookie_edit")
    assert not preflight_steps([step], service_tier=1, paygate_tier=2, valid_keys=keys)["ok"]


def extend(seconds=5, **kwargs):
    return dict(op="extend_video", video_media_id="clip", step_id="e", prompt="go",
                duration=seconds, **kwargs)


@pytest.mark.parametrize("service,paygate,flags,status", [
    (1, 2, [True], "confirmed"), (1, 1, [True], "unknown"), (None, None, [True], "unknown"),
    (0, 0, [True], "unknown"), (True, 2, [True], "unknown"), (1, 2, [None], "unknown"),
    (1, 2, [False], "ineligible"), (1, 2, [], "ineligible"), (1, 2, [True, False], "unknown"),
])
def test_extend_checks_subscription_independently(service, paygate, flags, status):
    from dataclasses import replace
    models = [replace(variant("macaron_cookie_extend_5s"), enabled=flag) for flag in flags]
    report = preflight_steps([extend()], models=models, service_tier=service, paygate_tier=paygate,
                             max_credits=9, compare_models=True)
    row = report["steps"][0]
    assert report["budget"]["status"] == ("within_budget" if status == "confirmed" else "unverifiable")
    assert row["requires_paid_plan"] and row["extension_eligibility"] == status
    assert report["ok"] == bool(row["quote_id"]) == (status == "confirmed")
    omni = next(o for o in row["options"] if o["model"] == "omni")
    assert omni["extension_eligibility"] == status
    assert omni["price_rank"] == (1 if status == "confirmed" else None)


@pytest.mark.parametrize("aspect", ["9:16", "16:9"])
@pytest.mark.parametrize("seconds,refs,ok", [(3, 0, True), (10, 3, True), (11, 3, False), (3, 4, False)])
def test_extend_offline_conditional(aspect, seconds, refs, ok):
    row = preflight_steps([extend(seconds, aspect=aspect, refs=["img"] * refs)])["steps"][0]
    assert row["ok"] == ok and not row["quote_id"]
    if ok:
        assert row["extension_eligibility"] == "unknown" and "subscription" in row["warnings"][0]


async def test_unverified_extend_stops_before_any_upload(client):
    key = "macaron_cookie_extend_5s"
    client._cached_models = [variant(key)]
    client._cached_model_keys = {"video": {key}}
    client._ensure_video_media_id = AsyncMock()
    client._rpc.call.return_value = [100, 1, 1]
    with pytest.raises(ValidationError, match="subscription") as exc:
        await client.extend_video(PID, "local.mp4", "go", duration_seconds=5, references=["local.png"])
    assert exc.value.details["extension_eligibility"] == "unknown"
    client._ensure_video_media_id.assert_not_called()
    client._ensure_media_id.assert_not_called()
    client._call_guarded.assert_not_called()


async def test_unknown_subscription_does_not_reserve_batch_budget(client):
    from contextlib import nullcontext
    from gflow._batch_budget import configure, reserve
    client.list_models = AsyncMock(return_value=[variant("macaron_cookie_extend_5s")])
    driver = SimpleNamespace(client=AsyncMock(return_value=client), guard=lambda count: nullcontext())
    record = {"revision": 1}
    configure(record, 9, new=True)
    with pytest.raises(ValidationError, match="Invalid operation"):
        await reserve(driver, record, dict(count=1, step_id="e"), [extend()], 0)
    assert record["budget"]["estimated_committed"] == 0 and not record["budget"]["entries"]
