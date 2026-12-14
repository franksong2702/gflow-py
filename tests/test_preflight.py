"""Preflight plans a batch without uploading, submitting or spending credits (#40, P1)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from gflow._validate import check_video_request
from gflow.cli.main import CliState, cli
from gflow.exceptions import AuthError, ValidationError
from gflow.preflight import preflight_steps, preflight_with_client
from gflow.types import ModelVariant


def _omni_5s_key() -> str:
    return check_video_request(
        "omni", aspect_ratio="9:16", resolution="720p", duration_seconds=5, start=True, end=True
    ).model_key


def _catalog() -> list[ModelVariant]:
    # Quality is listed without a quote. An absent key is a different error.
    return [
        ModelVariant(
            key=_omni_5s_key(), family_id="omni", family_title="Omni", kind="video", credits_by_tier={1: 15, 2: 10}
        ),
        ModelVariant("veo_3_1_t2v_portrait", "quality", "Quality", "video", enabled=True),
    ]


def _three_shot_plan(tmp_path: Path) -> list[dict[str, Any]]:
    (tmp_path / "a.png").write_bytes(b"x")
    (tmp_path / "b.png").write_bytes(b"x")
    return [
        {"op": "upload", "step_id": "kf1", "path": "a.png"},
        {"op": "upload", "step_id": "kf2", "path": "b.png"},
        {"op": "generate_video", "step_id": "shot1", "model": "omni", "aspect": "9:16", "duration": 5,
         "start_frame": "$kf1", "end_frame": "$kf2", "prompt": "a"},
        # Incompatible: Veo can't encode a 5 s override in this client.
        {"op": "generate_video", "step_id": "shot2", "model": "fast", "aspect": "9:16", "duration": 5,
         "start_frame": "$kf2", "prompt": "b"},
        # Valid, but the catalog has no price for this key.
        {"op": "generate_video", "step_id": "shot3", "model": "quality", "aspect": "9:16", "prompt": "c"},
    ]


def test_three_shot_plan_reports_fix_and_unknown_cost(tmp_path: Path) -> None:
    report = preflight_steps(_three_shot_plan(tmp_path), models=_catalog(), service_tier=2, base_dir=tmp_path)
    steps = {s["step_id"]: s for s in report["steps"]}

    assert report["ok"] is False and report["submits_nothing"] is True
    assert steps["kf1"]["ok"] and steps["kf1"]["cost_basis"] == "no_generation"
    assert steps["shot1"]["ok"] and steps["shot1"]["mode"] == "START_END_FRAMES"
    assert (steps["shot1"]["estimated_credits"], steps["shot1"]["cost_basis"]) == (10, "catalog")

    assert not steps["shot2"]["ok"]
    assert "omni" in steps["shot2"]["errors"][0]["message"]  # actionable fix

    assert steps["shot3"]["ok"] and steps["shot3"]["cost_basis"] == "price_unknown"
    assert report["total_known_credits"] == 10
    assert report["unknown_cost_steps"] == [steps["shot3"]["index"]]


@pytest.mark.parametrize(
    ("max_credits", "status", "ok"),
    [(None, "not_set", True), (100, "unverifiable", False), (5, "over_budget", False)],
)
def test_budget_status(tmp_path: Path, max_credits: int | None, status: str, ok: bool) -> None:
    plan = [s for s in _three_shot_plan(tmp_path) if s["step_id"] != "shot2"]
    if max_credits == 5:
        plan = plan[:3]  # only priced steps, 10 credits > 5
    report = preflight_steps(plan, models=_catalog(), service_tier=2, max_credits=max_credits, base_dir=tmp_path)
    assert (report["budget"]["status"], report["ok"]) == (status, ok)


def test_offline_plan_never_guesses_prices(tmp_path: Path) -> None:
    report = preflight_steps(_three_shot_plan(tmp_path)[:3], base_dir=tmp_path)
    shot = report["steps"][2]
    assert shot["ok"] and shot["estimated_credits"] is None and shot["cost_basis"] == "unknown"
    assert report["catalog_loaded"] is False


@pytest.mark.parametrize(
    ("steps", "field", "needle"),
    [
        ([{"op": "generate_image", "base_image": "$prev", "prompt": "x"}], "base_image", "$prev"),
        ([{"op": "upload", "step_id": "a", "path": "missing.png"}], "path", "not found"),
        ([{"op": "generate_image", "refs": ["$nope"], "prompt": "x"}], "refs", "'$nope'"),
        ([{"op": "teleport"}], "op", "unsupported op"),
        ([{"op": "frame_save"}], "video_media_id", "video_media_id"),
    ],
)
def test_structural_errors_name_the_field(tmp_path: Path, steps, field, needle) -> None:
    report = preflight_steps(steps, base_dir=tmp_path)
    err = report["steps"][0]["errors"][0]
    assert err["field"] == field and needle in err["message"]


def test_duplicate_step_id_and_lowercase_op_normalization(tmp_path: Path) -> None:
    report = preflight_steps(
        [{"op": "Generate-Image", "step_id": "a", "prompt": "x"}, {"op": "generate_image", "step_id": "a", "prompt": "y"}],
        base_dir=tmp_path,
    )
    assert report["steps"][0]["ok"] and report["steps"][0]["op"] == "generate_image"
    assert "duplicate step_id" in report["steps"][1]["errors"][0]["message"]


def test_rejects_empty_plan() -> None:
    with pytest.raises(ValidationError):
        preflight_steps([])


async def test_with_client_uses_only_read_only_lookups(tmp_path: Path) -> None:
    calls: list[str] = []

    async def list_models() -> list[ModelVariant]:
        calls.append("list_models")
        return _catalog()

    async def get_credits() -> Any:
        calls.append("get_credits")
        return SimpleNamespace(service_tier=1)

    # Any other attribute access (upload, generate, browser) would raise AttributeError.
    client = SimpleNamespace(list_models=list_models, get_credits=get_credits)
    report = await preflight_with_client(client, _three_shot_plan(tmp_path)[:3], base_dir=tmp_path)
    assert calls == ["list_models", "get_credits"]
    assert report["service_tier"] == 1 and report["steps"][2]["estimated_credits"] == 15


async def test_with_client_falls_back_offline_when_catalog_fails(tmp_path: Path) -> None:
    async def list_models() -> Any:
        raise AuthError("expired")

    report = await preflight_with_client(SimpleNamespace(list_models=list_models), _three_shot_plan(tmp_path)[:3], base_dir=tmp_path)
    assert report["catalog_error"]["code"] == "AUTH_EXPIRED"
    assert report["catalog_loaded"] is False and report["ok"] is True


def test_cli_dry_run_offline_submits_nothing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("GFLOW_MAX_CREDITS", raising=False)

    def _no_client(self: CliState) -> Any:
        raise AssertionError("dry-run --offline must not create a Flow client")

    monkeypatch.setattr(CliState, "make_client", _no_client)
    manifest = tmp_path / "plan.json"
    manifest.write_text(json.dumps({"steps": _three_shot_plan(tmp_path)}), encoding="utf-8")
    res = CliRunner().invoke(cli, ["--json", "batch", str(manifest), "--dry-run", "--offline"])
    assert res.exit_code == 2, res.output
    report = json.loads(res.output)
    assert report["submits_nothing"] is True
    assert [s["ok"] for s in report["steps"]] == [True, True, True, False, True]
    assert report["steps"][2]["options"]
    assert all(o["price_rank"] is None for o in report["steps"][2]["options"])


def test_cli_offline_requires_dry_run(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "home"))
    manifest = tmp_path / "plan.json"
    manifest.write_text(json.dumps({"steps": [{"op": "generate_image", "prompt": "x"}]}), encoding="utf-8")
    res = CliRunner().invoke(cli, ["batch", str(manifest), "--offline"])
    assert res.exit_code == 2 and "--dry-run" in res.output


async def test_mcp_flow_preflight_offline(tmp_path: Path, monkeypatch) -> None:
    from gflow.mcp._jobs import JobStore
    from gflow.mcp.server import create_server

    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("GFLOW_MAX_CREDITS", raising=False)

    class _NoClient:
        async def __aenter__(self) -> Any:
            raise AssertionError("offline preflight must not open a client")

        async def __aexit__(self, *args: Any) -> None:
            return None

    server = create_server(client_factory=_NoClient, job_store=JobStore(tmp_path / "jobs.json"))
    tool = await server.get_tool("flow_preflight")
    assert tool is not None and "without uploading" in (tool.description or "")
    result = await tool.fn(
        steps=[{"op": "upload", "path": "/definitely/not/here.png"}, {"op": "generate_image", "prompt": "x"}],
        max_credits=50,
        offline=True,
    )
    assert result["steps"][0]["ok"] is True  # local files are not probed over MCP
    assert result["budget"]["status"] == "unverifiable" and result["ok"] is False
