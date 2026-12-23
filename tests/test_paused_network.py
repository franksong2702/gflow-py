"""A risk pause must precede client creation as well as each new transport request."""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from click.testing import CliRunner
from fastmcp.exceptions import ToolError

from gflow._mcp_pause import PauseStore
from gflow._rpc import FlowHttpRpc
from gflow.cli.main import cli
from gflow.client import FlowClient
from gflow.exceptions import RiskChallengedError
from gflow.mcp.server import create_server


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.setenv("GFLOW_STATS", "0")


@pytest.mark.parametrize("args", [
    ["usage"], ["list"], ["media"], ["poll", "m"], ["download", "m"], ["login"],
])
def test_cli_no_session(args):
    PauseStore("work").record("risk")
    with patch.object(FlowClient, "from_storage") as factory, patch("gflow.cli.session.login_via_browser") as login:
        result = CliRunner().invoke(cli, ["--json", "-p", "work", *args])
        login.assert_not_called()
        factory.assert_not_called()
        assert result.exit_code == 6 and json.loads(result.output)["error_code"] == "RISK_CHALLENGED"


@pytest.mark.parametrize("name,kwargs", [
    ("account_usage", {}), ("project_list", {}), ("project_contents", {"project_id": "p"}),
    ("get_media", {"media_id": "m", "include_checksum": True}),
    ("poll_media", {"media_ids": ["m"], "wait": False}),
    ("generate_image", {"project_id": "p", "prompt": "x", "wait": False}),
])
async def test_mcp_no_bootstrap_even_if_cli_pauses_after_start(name, kwargs):
    factory = MagicMock(side_effect=AssertionError("bootstrap"))
    server = create_server(profile="work", client_factory=factory, restricted=True)
    PauseStore("work").record("risk")
    with pytest.raises(ToolError, match="RISK_CHALLENGED"):
        await (await server.get_tool("flow_" + name)).fn(**kwargs)
    factory.assert_not_called()
    assert (await (await server.get_tool("flow_scheduler_status")).fn())["paused_reason"] == "RISK_CHALLENGED"


@pytest.mark.parametrize("method,name,kwargs", [
    ("get_credits", "account_usage", {}), ("list_projects", "project_list", {}),
    ("get_project_contents", "project_contents", {"project_id": "p"}),
    ("get_project", "project_use", {"project_id": "p"}),
    ("get_project", "project_delete", {"project_id": "p"}),
    ("get_media", "get_media", {"media_id": "m"}),
    ("__aenter__", "account_usage", {}),
])
async def test_read_stop_reaches_cli(method, name, kwargs):
    client = MagicMock()
    client.whoami = AsyncMock()
    setattr(client, method, AsyncMock(side_effect=RiskChallengedError("stop")))
    server = create_server(profile="work", client_factory=lambda: client)
    with pytest.raises(ToolError, match="RISK_CHALLENGED"):
        await (await server.get_tool("flow_" + name)).fn(**kwargs)
    assert PauseStore("work").active() == "risk"
    assert PauseStore("other").owner("risk") == "work"
    with patch.object(FlowClient, "from_storage") as factory:
        result = await asyncio.to_thread(CliRunner().invoke, cli, ["--json", "-p", "work", "usage"])
        assert result.exit_code == 6
        factory.assert_not_called()


async def test_redirect_rechecks_pause_before_second_request():
    rpc = FlowHttpRpc(httpx.Cookies())
    rpc._profile = "work"
    calls = []

    def transport(request):
        calls.append(request.method)
        PauseStore("work").record("risk")
        if len(calls) > 1:
            pytest.fail("followed redirect after a risk pause")
        return httpx.Response(302, headers={"Location": "/next"})

    await rpc._client.aclose()
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport), follow_redirects=True,
                                 event_hooks={"request": [rpc._record_request]}) as client:
        rpc._client = client
        with pytest.raises(RiskChallengedError):
            await rpc.bootstrap()
    assert calls == ["GET"]


async def test_signed_download_pauses_but_local_export_still_works():
    from gflow.mcp._filelink import FileLinkSigner, FileTransferConfig
    from gflow.mcp._fileroutes import get_exports_dir

    links = FileTransferConfig(signer=FileLinkSigner(b"x" * 32), base_url="https://example.test")
    remote = links.download_url_for_media("m")
    local = links.download_url_for_export("saved.mp4")
    (get_exports_dir() / "saved.mp4").write_bytes(b"offline")
    client = MagicMock()
    client.get_media = AsyncMock(side_effect=RiskChallengedError("private"))
    factory = MagicMock(return_value=client)
    server = create_server(profile="work", client_factory=factory, file_transfer=links)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.http_app())) as http:
        for _ in range(2):
            result = await http.get(remote)
            assert result.status_code == 403 and result.text == "RISK_CHALLENGED"
        assert (await http.get(local)).content == b"offline"
    client.get_media.assert_awaited_once()
    assert PauseStore("work").active() == "risk"


async def test_temp_profile_risk_marker_belongs_to_target_and_blocks_siblings():
    server = create_server(profile="work", client_factory=MagicMock())
    fn = (await server.get_tool("flow_project_list")).fn
    with patch.object(FlowClient, "from_storage") as factory:
        client = factory.return_value.__aenter__.return_value
        client.list_projects = AsyncMock(side_effect=RiskChallengedError("stop"))
        for _ in range(2):
            with pytest.raises(ToolError, match="RISK_CHALLENGED"):
                await fn(profile="target")
        factory.assert_called_once_with(profile="target")
    assert PauseStore("target").owner("risk") == "target"
    assert PauseStore("work").owner("risk") == "target"


async def test_storage_failure_stops_warm_client_in_memory(monkeypatch):
    client = MagicMock()
    client.get_media = AsyncMock(side_effect=RiskChallengedError("stop"))
    server = create_server(profile="work", client_factory=lambda: client)
    monkeypatch.setattr(PauseStore, "record", MagicMock(side_effect=PermissionError))
    for _ in range(2):
        with pytest.raises(ToolError, match="RISK_CHALLENGED"):
            await (await server.get_tool("flow_get_media")).fn(media_id="m")
    client.get_media.assert_awaited_once()
    status = await (await server.get_tool("flow_scheduler_status")).fn()
    assert status["pause_storage_error"] and status["paused_reason"] == "RISK_CHALLENGED"


@pytest.mark.parametrize("mode", ["image", "video", "workflow"])
async def test_risk_during_wait_keeps_submitted_ids(tmp_path, mode):
    from gflow.types import MediaItem

    rpc = FlowHttpRpc(httpx.Cookies())
    client = FlowClient(rpc, profile="work", storage_state_path=tmp_path / "unused")
    client._get_valid_model_keys = AsyncMock(return_value=None)
    client._enforce_credit_budget = AsyncMock()
    client.resolve_project_id = AsyncMock(return_value="p")
    items = [MediaItem("a", "p", workflow_id="wa"), MediaItem("b", "p", workflow_id="wb")]

    async def submitted(*args):
        PauseStore("work").record("risk")
        return []

    client._call_guarded = AsyncMock(side_effect=submitted)
    parse = "video.parse_generation_response" if mode == "video" else (
        "image.parse_poll_image_status_resp" if mode == "workflow" else "image.parse_generation_response")
    try:
        with patch("gflow._client." + parse, return_value=items):
            with pytest.raises(RiskChallengedError) as stop:
                if mode == "video":
                    await client.generate_video("p", "x", count=2)
                else:
                    await client.generate_image("p", "x", count=2, async_mode=mode == "workflow")
        error = stop.value.to_error_payload()["error"]
        assert error["charged"] == "maybe" and error["next_action"] == "reconcile"
        assert not error["retriable"] and error["details"]["paused_reason"] == "RISK_CHALLENGED"
        if mode == "workflow":
            assert error["details"]["workflow_ids"] == ["wa", "wb"]
        else:
            assert error["details"]["media_ids"] == ["a", "b"]
        client._call_guarded.assert_awaited_once()
    finally:
        await client.close()
