"""Agent-facing capability discovery, isolated from live Flow accounts."""

import json
from unittest.mock import AsyncMock, Mock

import pytest
from click.testing import CliRunner
from fastmcp.exceptions import ToolError

from gflow.capabilities import capabilities
from gflow.cli.main import CliState, cli
from gflow.exceptions import RateLimitedError
from gflow.mcp._jobs import JobStore
from gflow.mcp.server import create_server
from gflow.preflight import preflight_steps
from gflow.types import ModelVariant


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "home"))


def variant(key, enabled, kind="video"):
    return ModelVariant(key=key, family_id="test", family_title="test", kind=kind, enabled=enabled)


def row(report, alias, mode):
    return next(r for r in report["capabilities"] if r["model"] == alias and r["mode"] == mode)


def test_offline_preserves_documented_and_implemented_differences():
    report = capabilities("video")
    lite = row(report, "lite", "TEXT")
    assert lite["documented"]["seconds"] == [4, 6, 8]
    assert lite["implemented"]["seconds"] == [8]
    assert not row(report, "lite", "EXTEND_VIDEO")["implemented"]["supported"]
    assert row(report, "fast", "TEXT")["documented"]["supported"] is None
    assert lite["account"]["status"] == "unknown"
    assert all(r["live_verified"] is None for r in report["capabilities"])
    assert not report["catalog_loaded"] and report["submits_nothing"]


@pytest.mark.parametrize("mode,inputs", [
    ("TEXT", {}), ("START_FRAME", {"start_frame": "a"}),
    ("START_END_FRAMES", {"start_frame": "a", "end_frame": "b"}),
    ("REFERENCES", {"refs": ["a"]}), ("EXTEND_VIDEO", {"video_media_id": "a"}),
])
def test_omni_agrees_with_batch_preflight(mode, inputs):
    op = "extend_video" if mode == "EXTEND_VIDEO" else "generate_video"
    step = {"op": op, "model": "omni", "prompt": "test", **inputs}
    seconds = row(capabilities("video"), "omni", mode)["implemented"]["seconds"]
    for duration in (2, 3, 6, 10, 11, 15, 16):
        plan = preflight_steps([{**step, "duration": duration}])
        assert plan["ok"] == (duration in seconds)


def test_partial_catalog_never_confirms_a_render():
    catalog = [
        variant("macaron_cookie_t2v_4s", True),
        variant("macaron_cookie_t2v_6s", False),
        variant("macaron_cookie_t2v_7s", None),
        variant("macaron_cookie_t2v_8s", True),
        variant("macaron_cookie_t2v_8s", False),
    ]
    item = row(capabilities("video", models=catalog), "omni", "TEXT")
    groups = item["account"]["seconds_by_status"]
    assert groups["enabled"] == [4]
    assert groups["disabled"] == [6]
    assert groups["unknown"] == [7, 8]
    assert 5 in groups["not_listed"]
    assert item["live_verified"] is None


async def test_mcp_and_cli_offline_match_without_client(tmp_path, monkeypatch):
    factory = Mock(side_effect=AssertionError("unexpected Flow client"))
    monkeypatch.setattr(CliState, "make_client", factory)
    server = create_server(client_factory=factory, job_store=JobStore(tmp_path / "jobs.json"))
    tool = await server.get_tool("flow_capabilities")
    result = await tool.fn(kind="image")
    invocation = CliRunner().invoke(cli, ["--json", "capabilities", "--kind", "image"])
    assert invocation.exit_code == 0, invocation.output
    assert json.loads(invocation.output) == result
    assert {r["model"] for r in result["capabilities"]} == {"3", "2.1", "pro", "lite"}
    factory.assert_not_called()


async def test_catalog_refresh_and_stop_signal(tmp_path):
    class Client:
        async def __aenter__(self):
            return self

        list_models = AsyncMock(side_effect=[
            [variant("BELUGA", True, "image")],
            [variant("BELUGA", False, "image")],
            RateLimitedError("pause"),
        ])

    server = create_server(client_factory=Client, job_store=JobStore(tmp_path / "jobs.json"))
    tool = await server.get_tool("flow_capabilities")
    for status in ("enabled", "disabled"):
        result = await tool.fn(kind="image", offline=False)
        assert row(result, "2.1", "IMAGE")["account"]["status"] == status
        assert row(result, "3", "IMAGE")["account"]["status"] == "not_listed"
        assert result["catalog_read_at"]
    with pytest.raises(ToolError) as exc:
        await tool.fn(kind="image", offline=False)
    assert json.loads(str(exc.value))["error_code"] == "RATE_LIMITED"
    assert Client.list_models.await_count == 3


def test_documentation_snapshot_does_not_overclaim():
    report = capabilities("video")
    omni_frames = row(report, "omni", "START_END_FRAMES")
    assert omni_frames["documented"]["supported"] is None and "first-and-last" in omni_frames["documented"]["note"]
    assert omni_frames["implemented"]["supported"] is True  # client support is reported separately
    assert row(report, "lite", "START_END_FRAMES")["documented"]["supported"] is True
    assert "not covered" in row(report, "fast", "TEXT")["documented"]["note"].lower()


def test_unknown_image_alias_does_not_break_the_report(monkeypatch):
    import gflow.capabilities as caps

    def _reject(model, **kwargs):
        raise caps.ValidationError(f"retired: {model}")

    monkeypatch.setattr(caps, "check_image_request", _reject)
    rows = [r for r in caps.capabilities("image")["capabilities"]]
    assert rows and all(r["implemented"]["supported"] is False for r in rows)

