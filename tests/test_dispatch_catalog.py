"""No live account or browser. The transport allows only catalog and credit reads."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp.exceptions import ToolError

from gflow._proto import RPC_CREDITS, RPC_MODELS
from gflow.client import FlowClient
from gflow.exceptions import CreditCapExceededError, RpcError, ValidationError
from gflow.mcp.server import create_server

OMNI = "macaron_cookie_i2v_4s"
PID = "00000000-0000-0000-0000-000000000001"


def family(key, enabled=True, price=10):
    return ["test", [[key, None, None, None, [[1, [[None, price]]]]]], enabled, "test"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.delenv("GFLOW_MAX_CREDITS", raising=False)
    rpc = MagicMock()
    rpc.bootstrap = AsyncMock()
    rpc.close = AsyncMock()
    rpc.videos = [family("veo_3_1_i2v_lite")]
    rpc.images = []

    async def read(code, payload):
        if code == RPC_MODELS:
            return [[None, None, None, None, rpc.videos, rpc.images]]
        assert code == RPC_CREDITS
        return [100, 1]

    rpc.call = AsyncMock(side_effect=read)
    c = FlowClient(rpc, storage_state_path=tmp_path / "unused")
    c._call_guarded = AsyncMock(side_effect=AssertionError("unexpected submission"))
    c._ensure_media_id = AsyncMock(side_effect=AssertionError("unexpected upload"))
    c._ensure_video_media_id = AsyncMock(side_effect=AssertionError("unexpected upload"))
    c.get_media = AsyncMock(return_value=None)
    return c


@pytest.mark.parametrize("op,args,kwargs", [
    ("generate_image", ("prompt",), dict(base_image="local.png")),
    ("generate_video", ("prompt",), dict(start_frame="local.png")),
    ("extend_video", ("clip", "prompt"), {}),
    ("edit_video", ("clip", "prompt"), {}),
    ("upsample_video", ("clip",), dict(aspect_ratio="16:9")),
])
async def test_missing_keys_block_before_upload_or_render(client, op, args, kwargs):
    with pytest.raises(ValidationError) as error:
        await getattr(client, op)(PID, *args, **kwargs)
    assert error.value.charged == "no"
    assert error.value.details["catalog_status"] == "not_listed"
    client._call_guarded.assert_not_called()
    client._ensure_media_id.assert_not_called()
    client._ensure_video_media_id.assert_not_called()


async def test_disabled_even_if_other_kind_enabled(client):
    client._rpc.videos = [family(OMNI, False)]
    client._rpc.images = [family(OMNI)]
    with pytest.raises(ValidationError) as error:
        await client.generate_video(PID, "sample", start_frame="test")
    assert error.value.details["catalog_status"] == "disabled"


async def test_read_failure_is_not_an_ambiguous_render(client):
    client._rpc.call.side_effect = RpcError("catalog offline")
    with pytest.raises(RpcError) as error:
        await client.generate_video(PID, "sample")
    assert error.value.charged == "no" and error.value.next_action != "reconcile"
    client._rpc.call.assert_awaited_once()
    client._call_guarded.assert_not_called()


async def test_edit_budget_uses_actual_entry_tier_before_upload(client):
    client._rpc.videos = [family("macaron_cookie_edit", price=1), family("macaron_cookie_edit_entry", price=20)]
    with pytest.raises(CreditCapExceededError) as error:
        await client.edit_video(PID, "clip", "edit", max_credits=5)
    assert error.value.details["model_key"] == "macaron_cookie_edit_entry"
    assert error.value.details["reason"] == "price_unknown"
    client.get_media.assert_not_called()


async def test_direct_mcp_rejection_does_not_create_an_uncertain_job(client):
    server = create_server(profile="test", client_factory=lambda: client, restricted=True)
    args = dict(prompt="test", project_id=PID, start_frame_media_id=PID, model="fast",
                wait=False, idempotency_key="same")
    for _ in range(2):
        with pytest.raises(ToolError) as error:
            await server.call_tool("flow_generate_video", args)
        detail = json.loads(str(error.value))["error"]
        assert detail["charged"] == "no" and detail["details"]["catalog_status"] == "not_listed"
    client._rpc.call.assert_awaited_once_with(RPC_MODELS, [])
    client._call_guarded.assert_not_called()


async def test_expired_catalog_is_refreshed_and_new_disable_is_honored(client):
    client._rpc.videos = [family(OMNI)]
    await client.list_models()
    client._catalog_expires = 0
    client._rpc.videos = [family(OMNI, False)]
    with pytest.raises(ValidationError, match="disabled"):
        await client.generate_video(PID, "sample", start_frame="test")
    assert client._rpc.call.await_count == 2


async def test_failed_refresh_does_not_restore_cached_access(client):
    client._rpc.videos = [family(OMNI)]
    await client.list_models()
    client._rpc.call.side_effect = RpcError("catalog offline")
    with pytest.raises(RpcError):
        await client.list_models()
    with pytest.raises(RpcError):
        await client.generate_video(PID, "sample", start_frame="test")
    assert client._rpc.call.await_count == 3
    client._call_guarded.assert_not_called()


@pytest.mark.parametrize("prices", [(1, 20), (20, 1), (-1,)])
async def test_malformed_or_duplicate_quotes_cannot_underprice_a_capped_call(client, prices):
    client._rpc.videos = [family(OMNI, price=p) for p in prices]
    with pytest.raises(CreditCapExceededError):
        await client.generate_video(PID, "sample", start_frame="test", max_credits=5)
    client._ensure_media_id.assert_not_called()
    client._call_guarded.assert_not_called()


async def test_uncapped_batch_rejection_stays_pending_across_restart(client):
    args = dict(project_id=PID, batch_key="demo")
    server = create_server(profile="test", client_factory=lambda: client, restricted=True)
    step = dict(op="generate_video", model="fast", start_frame=PID, prompt="sample", step_id="one")
    with pytest.raises(ToolError, match="not_listed"):
        await server.call_tool("flow_batch_submit", dict(args, steps=[step]))
    again = create_server(profile="test", client_factory=lambda: client, restricted=True)
    status = (await again.call_tool("flow_batch_status", args)).structured_content
    assert status["status"] == "pending"
    client._call_guarded.assert_not_called()


async def test_default_mcp_quote_matches_standalone_and_batch(client):
    from gflow.mcp.tools_batch import _arguments
    from gflow._proto import build_generate_video_req

    client._rpc.videos = [family(OMNI, price=7), family("veo_3_1_i2v_s_fast_ultra", price=17)]
    server = create_server(profile="test", client_factory=lambda: client, restricted=True)
    step = dict(op="generate_video", prompt="clip", start_frame=PID, step_id="v")
    report = (await server.call_tool("flow_preflight", {"steps": [step]})).structured_content
    assert report["ok"] and report["total_known_credits"] == 7
    assert report["steps"][0]["model_key"] == OMNI
    batch = _arguments(step, [])
    assert (batch["model"], batch["duration_seconds"]) == ("omni", 4)
    _, payload, _ = build_generate_video_req(PID, "clip", start_frame_media_id=PID)
    assert payload[0][0][1] == OMNI
    client.generate_video = AsyncMock(side_effect=CreditCapExceededError("offline stop"))
    with pytest.raises(ToolError, match="offline stop"):
        await server.call_tool("flow_generate_video", dict(prompt="clip", project_id=PID, start_frame_media_id=PID))
    args = client.generate_video.await_args.kwargs
    assert (args["model"], args["duration_seconds"]) == ("omni", 4)


@pytest.mark.parametrize("target,key", [
    ("720p", "omni_upsampler_360p"), ("1080p", "veo_3_1_upsampler_1080p"),
    ("4k", "veo_3_1_upsampler_4k"),
])
async def test_upscale_zero_scalar_does_not_verify_overage(client, target, key):
    client._rpc.videos = [family(key, price=0)]
    with pytest.raises(CreditCapExceededError) as error:
        await client.upsample_video(PID, "clip", target=target, aspect_ratio="16:9", max_credits=50)
    assert error.value.details["reason"] == "price_unknown"
    client._call_guarded.assert_not_called()


@pytest.mark.parametrize("size", ["360p", "1080p", "4k"])
async def test_incompatible_delivery_stops_before_upload(client, size):
    client._rpc.videos = [family(OMNI)]
    with pytest.raises(ValidationError):
        await client.generate_video(PID, "x", resolution=size, start_frame="frame.png")
    client._ensure_media_id.assert_not_called()
    client._call_guarded.assert_not_called()


@pytest.mark.parametrize("entry", ["sdk", "mcp"])
async def test_expired_catalog_cannot_keep_paid_extension_access(client, entry):
    client._rpc.videos = [family("macaron_cookie_extend_3s")]
    await client.list_models()
    client._cached_service_tier, client._cached_paygate_tier = 1, 2
    client._catalog_expires = 0.0
    client._rpc.call.reset_mock()
    if entry == "sdk":
        with pytest.raises(ValidationError, match="subscription"):
            await client.extend_video(PID, "clip", "move", duration_seconds=3)
    else:
        server = create_server(profile="test", client_factory=lambda: client, restricted=True)
        with pytest.raises(ToolError, match="subscription") as error:
            await server.call_tool("flow_extend_video", dict(
                project_id=PID, video_media_id=PID, prompt="move", duration_seconds=3, wait=False))
        assert json.loads(str(error.value))["error"]["charged"] == "no"
    assert [call.args[0] for call in client._rpc.call.await_args_list] == [RPC_MODELS, RPC_CREDITS]
    client._ensure_video_media_id.assert_not_called()
    client._call_guarded.assert_not_called()
