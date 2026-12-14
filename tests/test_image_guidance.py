"""Image planning limits use synthetic data without accessing an account."""
import json
from datetime import date
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from click.testing import CliRunner
from fastmcp.exceptions import ToolError

from gflow import _model_policy
from gflow.capabilities import capabilities
from gflow.cli.main import CliState, cli
from gflow.client import FlowClient
from gflow.exceptions import RiskChallengedError, ValidationError
from gflow.mcp.server import create_server
from gflow.preflight import preflight_steps
from gflow.types import MediaItem, ModelVariant


def image(model, count):
    return dict(op="generate_image", prompt="lake", model=model, refs=[f"ref-{i}" for i in range(count)])


@pytest.mark.parametrize("model", ["3", "Nano-Banana-3", "paper-volcano", "BELUGA_THINKING_MED"])
def test_reference_ceiling_is_per_image_request(model):
    assert preflight_steps([dict(image(model, 14), count=4)], check_local_files=False)["ok"]
    report = preflight_steps([image(model, 15)], check_local_files=False)
    assert not report["ok"]
    assert "14" in report["steps"][0]["errors"][0]["message"]


def test_documented_image_features_are_distinct_from_supported_fields(monkeypatch):
    monkeypatch.setattr(_model_policy, "_utc_today", lambda: date(2026, 12, 21))
    report = capabilities("image")
    by_model = {r["model"]: r for r in report["capabilities"]}
    nb = by_model["3"]
    assert nb["documented"]["native_resolutions"] == ["1K", "2K"]
    assert nb["implemented"]["native_resolution_selector"] is False
    assert nb["implemented"]["max_references"] == 14
    assert by_model["pro"]["documented"]["retirement_date"] == "2026-12-22"
    assert by_model["pro"]["account"]["status"] == "unknown"
    assert by_model["lite"]["documented"]["quota_pool"] == by_model["2.1"]["documented"]["quota_pool"]
    assert report["max_video_references"] == 3
    assert preflight_steps([image("2.1", 15)], check_local_files=False)["ok"]


def test_announce_catalog_and_documented_retirement_without_model_switching(monkeypatch):
    monkeypatch.setattr(_model_policy, "_utc_today", lambda: date(2026, 12, 21))
    pro = image("pro", 0)
    report = preflight_steps([pro])
    row = report["steps"][0]
    assert row["model_key"] == "GEM_PIX_2" and report["ok"]
    assert any("2026-12-22" in w and "Ultra" in w for w in row["warnings"])
    variant = ModelVariant("GEM_PIX_2", "pro", "Pro", "image", retirement_date="2026-12-24")
    fresh = preflight_steps([pro], models=[variant])["steps"][0]
    assert any("2026-12-24" in w and "catalog" in w for w in fresh["warnings"])
    assert fresh["model_key"] == row["model_key"]


async def test_mcp_and_sdk_reject_before_opening_client_or_upload(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    factory = Mock(side_effect=AssertionError("unexpected client"))
    server = create_server(client_factory=factory, restricted=True)
    refs = image("3", 15)["refs"]
    with pytest.raises(ToolError, match="14"):
        await server.call_tool("flow_generate_image", {"prompt": "lake", "reference_media_ids": refs})
    factory.assert_not_called()
    fake = MagicMock()
    fake._get_valid_model_keys = AsyncMock(return_value=None)
    with pytest.raises(ValidationError, match="14"):
        await FlowClient.generate_image(fake, "p", "lake", references=refs)
    fake._ensure_media_id.assert_not_called()
    fake._call_guarded.assert_not_called()


def test_cli_refuses_before_session(monkeypatch, tmp_path):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    factory = Mock(side_effect=AssertionError("unexpected client"))
    monkeypatch.setattr(CliState, "make_client", factory)
    result = CliRunner().invoke(cli, ["--json", "generate", "image", "lake"] + ["--ref", "sample.png"] * 15)
    assert result.exit_code == 2
    assert "14" in json.loads(result.output)["error"]["message"]
    factory.assert_not_called()


@pytest.mark.parametrize("options,reason", [
    ({"resolution": "2K"}, "resolution"),
    ({"native_resolution": "1K"}, "native_resolution"),
    ({"style_preset": "watercolor"}, "style_preset"),
    ({"refs": "frame"}, "list"),
    ({"refs": ["x"] * 15}, "14"),
])
def test_cli_rejects_unsupported_image_tail_before_creating_project(options, reason, tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    factory = Mock(side_effect=AssertionError("unexpected client"))
    monkeypatch.setattr(CliState, "make_client", factory)
    steps = [image("3", 0), {**image("3", 0), **options}]
    assert not preflight_steps(steps)["ok"]
    result = CliRunner().invoke(cli, ["--json", "batch", "-"], input=json.dumps({"create_project": "film", "steps": steps}))
    assert result.exit_code == 2 and reason in json.loads(result.output)["error"]["message"]
    factory.assert_not_called()


@pytest.mark.parametrize("model", ["pro", "Nano-Banana-Pro", "nano_banana_pro", " GEM_PIX_2 ", "GEM_PIX_2_UPSAMPLE_2K", "gem_pix_2_upsample_4k"])
def test_retired_even_with_stale_catalog(monkeypatch, model):
    monkeypatch.setattr(_model_policy, "_utc_today", lambda: date(2026, 12, 22))
    for models in (None, [ModelVariant("GEM_PIX_2", "pro", "Pro", "image", enabled=True)]):
        row = preflight_steps([image(model, 0)], models=models)["steps"][0]
        assert not row["ok"] and row["model_key"] is None
        assert "retired" in row["errors"][0]["message"]
        pro = next(r for r in capabilities("image", models=models)["capabilities"] if r["model"] == "pro")
        assert not pro["implemented"]["supported"] and not pro["documented"]["supported"]
    assert preflight_steps([image("3", 0)])["ok"]


async def test_retired_before_session(tmp_path, monkeypatch):
    monkeypatch.setattr(_model_policy, "_utc_today", lambda: date(2027, 1, 1))
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    factory = Mock(side_effect=AssertionError("unexpected client"))
    monkeypatch.setattr(CliState, "make_client", factory)
    server = create_server(client_factory=factory, restricted=True)
    with pytest.raises(ToolError, match="retired"):
        await server.call_tool("flow_generate_image", {"prompt": "lake", "model": "pro"})
    factory.assert_not_called()
    fake = MagicMock()
    with pytest.raises(ValidationError, match="retired"):
        await FlowClient.generate_image(fake, "p", "lake", model="GEM_PIX_2")
    fake._get_valid_model_keys.assert_not_called()


def test_retired_cli_before_session(tmp_path, monkeypatch):
    monkeypatch.setattr(_model_policy, "_utc_today", lambda: date(2027, 1, 1))
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    factory = Mock(side_effect=AssertionError("unexpected client"))
    monkeypatch.setattr(CliState, "make_client", factory)
    manifest = json.dumps({"create_project": "film", "steps": [image("3", 0), image("pro", 0)]})
    for args in (["batch", "-"], ["generate", "image", "lake", "--model", "pro"]):
        result = CliRunner().invoke(cli, ["--json", *args], input=manifest)
        assert result.exit_code == 2 and "retired" in result.output
    factory.assert_not_called()


def test_retirement_preserves_only_matching_history(monkeypatch):
    from gflow.mcp._batch import plan_steps, revise

    monkeypatch.setattr(_model_policy, "_utc_today", lambda: date(2026, 12, 21))
    steps = [dict(image("pro", 0), step_id="a"), dict(image("3", 0), step_id="b")]
    old = revise(plan_steps(steps), None)
    monkeypatch.setattr(_model_policy, "_utc_today", lambda: date(2026, 12, 22))
    with pytest.raises(ValidationError):
        plan_steps(steps, old)
    for status in ("running", "completed"):
        old["steps"][0].update(status=status, media_ids=["original"])
        assert revise(plan_steps(steps, old), old) is old
    with pytest.raises(ValidationError):
        plan_steps([dict(steps[0], prompt="changed"), steps[1]], old)


@pytest.fixture
def upscale_client(monkeypatch, tmp_path):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.setattr(_model_policy, "_utc_today", lambda: date(2026, 12, 22))
    client = MagicMock(spec=FlowClient)
    client.__aenter__.return_value = client
    client.upsample_image = FlowClient.upsample_image.__get__(client)
    client.get_media.return_value = MediaItem("old", "p", model_key="GEM_PIX_2")
    client.resolve_project_id.return_value = "p"
    monkeypatch.setattr("gflow._client.image.parse_upsample_image_sync_resp", lambda raw, scale: (b"png", ".png"))
    return client


@pytest.mark.parametrize("scale", ["2k", "4k"])
async def test_pro_upscale_stops_inside_mcp_session(upscale_client, scale):
    server = create_server(client_factory=lambda: upscale_client, restricted=True)
    with pytest.raises(ToolError, match="retired"):
        await server.call_tool("flow_upsample_image", {"media_id": "old", "scale": scale})
    upscale_client.get_media.assert_awaited_once_with("old")
    upscale_client._enforce_credit_budget.assert_not_called()
    upscale_client._call_guarded.assert_not_called()


def test_pro_upscale_stops_inside_cli_session(monkeypatch, upscale_client):
    monkeypatch.setattr(CliState, "make_client", lambda self: upscale_client)
    result = CliRunner().invoke(cli, ["--json", "upscale-image", "old", "--scale", "4k"])
    assert result.exit_code == 2 and "retired" in result.output
    upscale_client.__aenter__.assert_awaited_once()
    upscale_client.get_media.assert_awaited_once_with("old")
    upscale_client._call_guarded.assert_not_called()


@pytest.mark.parametrize("scale,cost", [("2k", 0), ("4k", None)])
@pytest.mark.parametrize("key", ["BELUGA_THINKING_MED", None, "GEM_PIX_2_UPSAMPLE_2K"])
async def test_other_or_missing_source_model_keeps_upscale_budget(upscale_client, scale, cost, key):
    upscale_client.get_media.return_value = MediaItem("img", "p", model_key=key)
    result = await upscale_client.upsample_image("p", "img", scale=scale, max_credits=5)
    upscale_client.get_media.assert_awaited_once_with("img")
    upscale_client._enforce_credit_budget.assert_awaited_once_with(
        f"image_upsample_{scale}", count=1, max_credits=5, known_unit_cost=cost,
    )
    upscale_client._call_guarded.assert_awaited_once()
    assert result["data"] == b"png"


async def test_before_cutoff_no_source_lookup(monkeypatch, upscale_client):
    monkeypatch.setattr(_model_policy, "_utc_today", lambda: date(2026, 12, 21))
    await upscale_client.upsample_image("p", "old")
    upscale_client.get_media.assert_not_called()
    upscale_client._enforce_credit_budget.assert_awaited_once()
    upscale_client._call_guarded.assert_awaited_once()


async def test_source_read_stop_is_not_an_unknown_model(upscale_client):
    upscale_client.get_media.side_effect = RiskChallengedError("stop")
    with pytest.raises(RiskChallengedError):
        await upscale_client.upsample_image("p", "old")
    upscale_client._call_guarded.assert_not_called()


@pytest.mark.parametrize("field", ["native_resolution", "resolution"])
@pytest.mark.parametrize("size", ["1K", "2K"])
@pytest.mark.parametrize("extra", [{}, {"base_image": "source"}, {"refs": ["ref"]}])
def test_nb3_native_size_not_proven_by_zero_price(field, size, extra):
    m = ModelVariant("BELUGA_THINKING_MED", "x", "x", "image", enabled=True, credits_by_tier={1: 0})
    step = dict(op="generate_image", model="3", prompt="x", **extra)
    def plan(**params):
        return preflight_steps([{**step, **params}], models=[m], compare_models=True,
                               service_tier=1, max_credits=0)["steps"][0]

    plain = plan()
    assert plain["ok"] and plain["quote_id"]
    row = plan(**{field: size})
    assert not row["ok"] and row["quote_id"] is None
    assert all(o["price_rank"] is None for o in row["options"])
    candidate = next(o for o in row["options"] if o["model"] == "3")
    assert candidate["requested_native_resolution"] == size
    assert candidate["native_resolution_selector"] is False and not candidate["compatible"]
    assert size in candidate["documented"]["native_resolutions"]
    assert "service default" in row["errors"][0]["message"]
