"""Lite duration evidence must agree before an agent commits a shot."""
import json
from unittest.mock import AsyncMock, Mock

import pytest
from click.testing import CliRunner

from gflow._proto import build_generate_video_req
from gflow.capabilities import capabilities
from gflow.cli.main import CliState, cli
from gflow.client import FlowClient
from gflow.exceptions import ValidationError
from gflow.preflight import preflight_steps, preflight_with_client
from gflow.types import ModelVariant

KEY = "veo_3_1_i2v_lite"


def lite(seconds):
    return ModelVariant(KEY, "x", "x", "video", duration_seconds=seconds, enabled=True, credits_by_tier={1: 5})


@pytest.mark.parametrize("model", ["lite", "veo-3.1-lite", "veo_3_1_lite", KEY])
@pytest.mark.parametrize("seconds", [4, 6])
def test_short_tail_stops_before_earlier_spend(tmp_path, monkeypatch, model, seconds):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    factory = Mock(side_effect=AssertionError("client opened"))
    monkeypatch.setattr(CliState, "make_client", factory)
    steps = [dict(op="generate_image", step_id="frame", prompt="x"),
             dict(op="generate_video", model=model, duration=seconds, start_frame="$frame", prompt="x")]
    result = CliRunner().invoke(cli, ["--json", "batch", "-"], input=json.dumps({"steps": steps}))
    assert result.exit_code == 2 and "duration_seconds" in result.output
    factory.assert_not_called()
    with pytest.raises(ValidationError, match="duration_seconds"):
        build_generate_video_req("p", "x", model=model, duration_seconds=seconds, start_frame_media_id="frame")


@pytest.mark.parametrize("durations,ok", [([4], False), ([8, 6], False), ([6, 8], False), ([8], True), ([None], True)])
def test_lite_catalog_evidence(durations, ok):
    models = [lite(d) for d in durations]
    report = preflight_steps([dict(op="generate_video", model="lite", duration=8, start_frame="a", prompt="x")],
                             models=models, service_tier=1, compare_models=True, max_credits=5)
    row = report["steps"][0]
    choice = next(o for o in row["options"] if o["model"] == "lite")
    assert report["ok"] == bool(row["quote_id"]) == bool(choice["price_rank"]) == ok
    assert row["estimated_credits"] == (5 if ok else None)
    entry = next(r for r in capabilities("video", models=models)["capabilities"]
                 if r["model"] == "lite" and r["mode"] == "START_FRAME")
    assert entry["implemented"]["seconds"] == [8]
    assert (entry["account"]["status"] == "enabled") == ok


async def test_lite_conflict_before_upload(tmp_path):
    c = FlowClient(Mock(), storage_state_path=tmp_path / "unused")
    c._cached_models = [lite(4)]
    c._cached_model_keys = {"video": {KEY}}
    c._ensure_media_id = AsyncMock(side_effect=AssertionError("upload"))
    with pytest.raises(ValidationError, match="duration"):
        await c.generate_video("p", "x", model="lite", start_frame="frame")
    c._ensure_media_id.assert_not_called()


@pytest.mark.parametrize("inputs,key", [
    ({}, "veo_3_1_t2v_lite"),
    ({"start_frame_media_id": "a"}, KEY),
    ({"start_frame_media_id": "a", "end_frame_media_id": "b"}, "veo_3_1_interpolation_lite"),
    ({"reference_media_ids": ["a"]}, "veo_3_1_r2v_lite"),
])
def test_lite_layout_keeps_eight_seconds_only(inputs, key):
    for seconds in (4, 6):
        with pytest.raises(ValidationError, match="duration_seconds"):
            build_generate_video_req("p", "x", model="lite", duration_seconds=seconds, **inputs)
    _, payload, _ = build_generate_video_req("p", "x", model="lite", duration_seconds=8, **inputs)
    assert key in payload[0][0]


@pytest.mark.parametrize("other", [4, "6", None, True])
def test_conflicting_duration_fields_never_quote_or_start_batch(tmp_path, monkeypatch, other):
    step = dict(op="generate_video", model="lite", prompt="x", start_frame="frame",
                duration=8, duration_seconds=other)
    report = preflight_steps([step], models=[lite(8)], service_tier=1, max_credits=5, compare_models=True)
    assert not report["ok"] and not report["steps"][0]["quote_id"]
    assert not any(o["quotable"] for o in report["steps"][0]["options"])
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    factory = Mock(side_effect=AssertionError("client opened"))
    monkeypatch.setattr(CliState, "make_client", factory)
    result = CliRunner().invoke(cli, ["--json", "batch", "-"], input=json.dumps({
        "steps": [dict(op="generate_image", prompt="x"), step]}))
    assert result.exit_code == 2 and "duration" in result.output
    factory.assert_not_called()


def test_matching_duration_spellings_still_work():
    step = dict(op="generate_video", model="lite", prompt="x", start_frame="frame",
                duration=8, duration_seconds="8")
    assert preflight_steps([step], models=[lite(8)], service_tier=1)["steps"][0]["quote_id"]


async def test_whole_plan_preflight_detects_late_catalog_conflict():
    steps = [dict(op="generate_image", prompt="x", step_id="frame"),
             dict(op="generate_video", prompt="y", model="lite", start_frame="$frame", duration=8)]
    assert preflight_steps(steps)["ok"]
    client = Mock(spec=["list_models", "get_credits"])
    image = ModelVariant("BELUGA_THINKING_MED", "x", "x", "image", enabled=True, credits_by_tier={1: 2})
    client.list_models = AsyncMock(return_value=[image, lite(8), lite(6)])
    client.get_credits = AsyncMock(return_value=Mock(service_tier=1, paygate_tier=None))
    report = await preflight_with_client(client, steps, require_session=True, compare_models=True)
    first, last = report["steps"]
    assert first["quote_id"] and not report["ok"]
    assert not last["quote_id"] and last["estimated_credits"] is None
    assert "duration" in str(last["errors"])
    client.list_models.assert_awaited_once()
    client.get_credits.assert_awaited_once()
