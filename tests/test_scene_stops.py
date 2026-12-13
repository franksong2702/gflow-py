"""A metadata read must not hide an account stop or cause a second mutation."""
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp.exceptions import ToolError

from gflow._client.scene import _SceneMixin
from gflow.client import FlowClient
from gflow.exceptions import (
    AuthError, NotFoundError, QuotaExceededError, RateLimitedError, RiskChallengedError, RpcError,
)
from gflow.mcp.server import create_server
from gflow.types import DecomposedLayer, ProjectContents, SceneClip

STOPS = [AuthError, QuotaExceededError, RateLimitedError, RiskChallengedError]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))

    class Studio(_SceneMixin):
        def __init__(self):
            self.resolve_project_id = AsyncMock(return_value="project")
            self._rpc = MagicMock(call=AsyncMock(return_value=[["scene", "cut"]]))
            self._scene_meta_cache = {}
            self.get_project_contents = AsyncMock(return_value=ProjectContents("project"))
            self.get_media = AsyncMock()

        async def __aenter__(self):
            return self

    return Studio()


@pytest.mark.parametrize("signal", STOPS)
async def test_stop_before_clip_write(client, signal):
    client.get_media.side_effect = signal("stop")
    with pytest.raises(signal):
        await client.add_scene_clips("project", "scene", ["one", "two"])
    client._rpc.call.assert_not_called()
    client.get_media.assert_awaited_once_with("one")


@pytest.mark.parametrize("signal", STOPS)
async def test_stop_during_metadata_enrichment(client, signal):
    client.get_media.side_effect = signal("stop")
    clips = [SceneClip(None, "scene", "wf", mid, i) for i, mid in enumerate(("one", "two"))]
    with pytest.raises(signal):
        await client._enrich_scene_clips("project", clips)
    client.get_media.assert_awaited_once_with("one")


async def test_missing_optional_detail_is_still_tolerated(client):
    client.get_media.side_effect = NotFoundError("not indexed yet")
    clip = SceneClip(None, "scene", "wf", "video", 0)
    assert await client._enrich_scene_clips("project", [clip]) == [clip]


@pytest.mark.parametrize("signal", [*STOPS, RpcError])
async def test_scene_write_then_read_error_preserves_scene_and_disables_replay(client, signal):
    client.get_scene = AsyncMock(side_effect=signal("refresh failed"))
    with pytest.raises(signal) as err:
        await client.rename_scene("project", "scene", "new")
    assert err.value.details["scene_id"] == "scene"
    assert err.value.details["resubmit"] is False
    assert err.value.details["resume_tool"] == "flow_scene_get"
    assert not err.value.retriable
    assert err.value.next_action == ("wait" if signal is RpcError else signal.next_action)
    client._rpc.call.assert_awaited_once()


async def test_read_risk_persists_and_stops_later_mcp_write(client):
    client.get_scene = AsyncMock(side_effect=RiskChallengedError("stop"))
    for name, fields in [("flow_scene_get", dict(scene_id="s")), ("flow_scene_create", {})]:
        server = create_server(profile="work", client_factory=lambda: client, restricted=True)
        with pytest.raises(ToolError) as err:
            await server.call_tool(name, fields)
        assert json.loads(str(err.value))["error_code"] == "RISK_CHALLENGED"
    client._rpc.call.assert_not_called()


@pytest.mark.parametrize("op", ["edit_video", "upsample_video"])
async def test_video_metadata_auth_failure_stops_before_submit(client, op):
    client._get_valid_model_keys = AsyncMock(return_value=None)
    client._enforce_credit_budget = AsyncMock()
    client._cached_service_tier = 1
    client._cached_paygate_tier = None
    client._video_tier = AsyncMock(return_value=1)  # Isolate metadata auth from the tier read in #95.
    client.get_media.side_effect = AuthError("expired")
    client._call_guarded = AsyncMock(return_value=[])
    with pytest.raises(AuthError):
        if op == "edit_video":
            await FlowClient.edit_video(client, "project", "movie", "rain", wait=False, allow_local_paths=False)
        else:
            await FlowClient.upsample_video(client, "project", "movie", wait=False)
    client.get_media.assert_awaited_once()
    client._call_guarded.assert_not_called()


async def test_layer_auth_failure_keeps_created_ids(client, monkeypatch):
    layers = [DecomposedLayer(i, mid, "wf") for i, mid in enumerate(("a", "b"))]
    monkeypatch.setattr("gflow._client.image.parse_decompose_image_layers_resp", lambda raw: layers)
    client._ensure_media_id = AsyncMock(return_value="source")
    client._call_guarded = AsyncMock(return_value=[])
    client.get_media.side_effect = AuthError("expired")
    with pytest.raises(AuthError) as err:
        await FlowClient.decompose_image_layers(client, "project", "source")
    assert err.value.details["layer_media_ids"] == ["a", "b"]
    assert err.value.next_action == "reauth"
    client.get_media.assert_awaited_once_with("a")
