"""Reject requests whose chosen video layout would drop the requested controls."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from click.testing import CliRunner
from fastmcp.exceptions import ToolError

from gflow._proto import build_generate_video_req
from gflow.cli.main import CliState, cli
from gflow.client import FlowClient
from gflow.exceptions import ValidationError
from gflow.mcp._jobs import JobStore
from gflow.mcp.server import create_server


@pytest.mark.parametrize("model", ["lite", "fast", "quality", "veo-3.1-lite"])
@pytest.mark.parametrize("duration", [4, 6])
def test_unencoded_duration_fails_closed(model, duration):
    with pytest.raises(ValidationError, match="duration_seconds"):
        build_generate_video_req("p", "prompt", model=model, duration_seconds=duration)


@pytest.mark.parametrize("inputs", [
    {"end_frame_media_id": "last"},
    {"start_frame_media_id": "first", "reference_media_ids": ["ref"]},
    {"start_frame_media_id": "first", "end_frame_media_id": "last", "reference_media_ids": ["ref"]},
    {"model": "lite", "extend_video_media_id": "clip"},
])
def test_incompatible_modes_raise(inputs):
    with pytest.raises(ValidationError):
        build_generate_video_req("p", "prompt", **inputs)


@pytest.mark.parametrize("inputs", [
    {"start_frame": "first.png", "references": ["actor.png"]},
    {"end_frame": "last.png"},
    {"model": "lite", "start_frame": "first.png", "duration_seconds": 6},
])
async def test_sdk_rejects_before_upload(inputs):
    client = SimpleNamespace(_get_valid_model_keys=AsyncMock(return_value=None), _ensure_media_id=AsyncMock())
    with pytest.raises(ValidationError):
        await FlowClient.generate_video(client, "p", "prompt", **inputs)
    client._ensure_media_id.assert_not_awaited()


async def test_mcp_rejects_before_opening_client(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "home"))
    factory = Mock(side_effect=AssertionError("invalid request opened a client"))
    server = create_server(client_factory=factory, job_store=JobStore(tmp_path / "jobs.json"))
    generate = (await server.get_tool("flow_generate_video")).fn
    for args in [{"model": "lite", "duration_seconds": 4},
                 {"start_frame_media_id": "first", "reference_media_ids": ["ref"]}]:
        with pytest.raises(ToolError) as exc:
            await generate(prompt="test", **args)
        assert json.loads(str(exc.value))["error_code"] == "INVALID_INPUT"
    factory.assert_not_called()


def test_keep_supported_modes():
    _, payload, _ = build_generate_video_req("p", "prompt", model="lite", duration_seconds=8)
    assert payload[0][0][1] == "veo_3_1_t2v_lite"
    _, payload, _ = build_generate_video_req(
        "p", "prompt", model="omni", duration_seconds=6, start_frame_media_id="first"
    )
    assert payload[0][0][1] == "macaron_cookie_i2v_6s"


@pytest.mark.parametrize("duration", [0, 4.5, True, None])
def test_batch_does_not_coerce_invalid_duration(tmp_path, monkeypatch, duration):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "home"))
    generate = AsyncMock(return_value=[])

    class Client:
        async def __aenter__(self):
            return SimpleNamespace(generate_video=generate)

        async def __aexit__(self, *args):
            pass

    monkeypatch.setattr(CliState, "make_client", lambda self: Client())
    step = {"op": "generate_video", "model": "omni", "prompt": "test", "duration": duration}
    result = CliRunner().invoke(cli, ["--json", "batch", "-"], input=json.dumps({"steps": [step]}))
    assert result.exit_code != 0
    assert json.loads(result.output)["error_code"] == "INVALID_INPUT"
    generate.assert_not_awaited()
