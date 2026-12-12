"""A local alias is not evidence that an account lists that exact model."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, AsyncMock

import pytest
from click.testing import CliRunner

from gflow.cli.main import CliState, cli
from gflow.mcp.server import create_server
from gflow.preflight import preflight_steps
from gflow.types import ModelVariant

FAST = "veo_3_1_i2v_s_fast_ultra"
LITE = "veo_3_1_i2v_lite"
SHOT = dict(op="generate_video", model="fast", duration=8, start_frame="frame", prompt="sample")


def variant(key=FAST, enabled=True, kind="video", price=10):
    return ModelVariant(key, "veo", "Veo", kind, enabled=enabled,
                        credits_by_tier={} if price is None else {1: price})


@pytest.mark.parametrize("model", ["fast", "quality"])
@pytest.mark.parametrize("cap", [None, 100])
def test_missing_alias_target_does_not_pass_or_switch_models(model, cap):
    plan = preflight_steps([dict(SHOT, model=model)], models=[variant(LITE)], max_credits=cap)
    row = plan["steps"][0]
    assert not plan["ok"] and not row["ok"]
    assert row["model_key"] != LITE and row["catalog_status"] == "not_listed"
    assert row["errors"][0]["field"] == "model"
    assert plan["budget"]["status"] == ("not_set" if cap is None else "unverifiable")


@pytest.mark.parametrize("catalog,status", [
    ([], "not_listed"), ([variant(kind="image")], "not_listed"),
    ([variant(enabled=False)], "disabled"),
])
def test_unavailable_even_with_no_cap(catalog, status):
    report = preflight_steps([SHOT], models=catalog)
    assert not report["ok"]
    assert report["steps"][0]["catalog_status"] == status
    assert report["steps"][0]["estimated_credits"] is None


def test_listed_without_quote_is_distinct_from_offline_or_unknown_flag():
    models = [variant(price=None)]
    row = preflight_steps([SHOT], models=models)["steps"][0]
    assert row["ok"] and row["catalog_status"] == "enabled" and row["cost_basis"] == "price_unknown"
    assert not preflight_steps([SHOT], models=models, max_credits=100)["ok"]
    offline = preflight_steps([SHOT])["steps"][0]
    assert offline["ok"] and offline["catalog_status"] == "unknown" and offline["cost_basis"] == "unknown"
    for flags in [(None,), (True, False)]:
        row = preflight_steps([SHOT], models=[variant(enabled=f) for f in flags])["steps"][0]
        assert row["catalog_status"] == "unknown" and row["warnings"]


@pytest.fixture
def source(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.delenv("GFLOW_MAX_CREDITS", raising=False)
    client = MagicMock()
    client.__aenter__.return_value = client
    client.list_models = AsyncMock(return_value=[variant(LITE)])
    client.get_credits = AsyncMock(return_value=SimpleNamespace(service_tier=1))
    return client


def test_cli_catalog_rejection(source, monkeypatch):
    monkeypatch.setattr(CliState, "make_client", lambda self: source)
    r = CliRunner().invoke(cli, ["--json", "batch", "-", "--dry-run"], input=json.dumps({"steps": [SHOT]}))
    assert r.exit_code == 2
    assert json.loads(r.output)["steps"][0]["catalog_status"] == "not_listed"
    source.generate_video.assert_not_called()


async def test_restricted_preflight_matches_discovery(source):
    server = create_server(profile="test", client_factory=lambda: source, restricted=True)
    discovery = await server.get_tool("flow_capabilities")
    caps = await discovery.fn(kind="video", offline=False)
    tool = await server.get_tool("flow_preflight")
    result = await tool.fn(steps=[SHOT, dict(SHOT, model="lite")])
    assert not result["ok"] and result["submits_nothing"]
    for row, model in zip(result["steps"], ["fast", "lite"]):
        cap = next(v for v in caps["capabilities"] if v["mode"] == "START_FRAME" and v["model"] == model)
        assert row["catalog_status"] == cap["account"]["status"]
    assert result["steps"][1]["estimated_credits"] == 10
    source.generate_video.assert_not_called()
