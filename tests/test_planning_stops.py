"""Catalog errors must reach the profile scheduler before a later submission."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp.exceptions import ToolError

from gflow.exceptions import AuthError, QuotaExceededError, RateLimitedError, RiskChallengedError, RpcError
from gflow.mcp.server import create_server


PLAN = [{"op": "generate_image", "prompt": "test"}]


@pytest.fixture
def planner(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.delenv("GFLOW_MAX_CREDITS", raising=False)
    source = MagicMock()
    source.list_models = AsyncMock(return_value=[])
    source.get_credits = AsyncMock()
    source.generate_image = AsyncMock()

    def connect():
        server = create_server(profile="test", client_factory=lambda: source, restricted=True)

        async def run(name, **kwargs):
            tool = await server.get_tool("flow_" + name)
            return await tool.fn(**kwargs)
        return run

    return source, connect


@pytest.mark.parametrize("signal", [RateLimitedError, QuotaExceededError, RiskChallengedError])
@pytest.mark.parametrize("tool,args,read", [
    ("capabilities", {"offline": False}, "list_models"),
    ("list_models", {}, "list_models"),
    ("preflight", {"steps": PLAN}, "list_models"),
    ("preflight", {"steps": PLAN}, "get_credits"),
])
async def test_catalog_stop_prevents_generation_but_not_offline_work(planner, signal, tool, args, read):
    source, connect = planner
    run = connect()
    getattr(source, read).side_effect = signal("stop", details={"retry_after_seconds": 120})
    with pytest.raises(ToolError) as err:
        await run(tool, **args)
    assert json.loads(str(err.value))["error_code"] == signal.error_code
    if signal is RateLimitedError:
        status = await run("scheduler_status")
        assert 0 < status["retry_after_seconds"] <= 120
    else:
        run = connect()
        assert (await run("scheduler_status"))["paused_reason"] == signal.error_code
    with pytest.raises(ToolError, match=signal.error_code):
        await run("generate_image", prompt="still blocked")
    source.generate_image.assert_not_called()
    if signal is not QuotaExceededError:
        with pytest.raises(ToolError, match=signal.error_code):
            await run("preflight", steps=PLAN)
    assert (await run("preflight", offline=True, steps=PLAN))["ok"]
    assert not (await run("capabilities", offline=True))["catalog_loaded"]
    source.list_models.assert_awaited_once()
    assert source.get_credits.await_count == int(read == "get_credits")


async def test_expired_login_requires_reauth_for_live_mcp_preflight(planner):
    source, connect = planner
    source.list_models.side_effect = AuthError("expired")
    run = connect()
    with pytest.raises(ToolError, match="reauth"):
        await run("preflight", steps=PLAN)
    assert (await run("scheduler_status"))["paused_reason"] is None


async def test_ordinary_lookup_failure_keeps_local_diagnostics(planner):
    source, connect = planner
    source.list_models.side_effect = RpcError("temporary")
    report = await connect()("preflight", steps=PLAN, max_credits=4)
    assert report["catalog_error"]["code"] == "UPSTREAM_ERROR"
    assert not report["ok"] and report["budget"]["status"] == "unverifiable"


def test_paused_cli_plans_offline_only(tmp_path, monkeypatch):
    from click.testing import CliRunner
    from gflow._mcp_pause import PauseStore
    from gflow.cli.main import CliState, cli

    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.delenv("GFLOW_MAX_CREDITS", raising=False)
    factory = MagicMock(side_effect=AssertionError("unexpected live session"))
    monkeypatch.setattr(CliState, "make_client", factory)
    PauseStore("work").record("risk")
    args = ["--profile", "work", "--json"]
    runner = CliRunner()
    for params in [["batch", "-", "--dry-run"], ["capabilities", "--account"], ["models"]]:
        result = runner.invoke(cli, args + params, input=json.dumps({"steps": PLAN}))
        assert result.exit_code == 6 and "RISK_CHALLENGED" in result.output
    offline = runner.invoke(cli, args + ["batch", "-", "--dry-run", "--offline"], input=json.dumps({"steps": PLAN}))
    assert offline.exit_code == 0 and json.loads(offline.output)["ok"]
    assert PauseStore("work").active() == "risk"
    factory.assert_not_called()
