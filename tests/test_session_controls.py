"""Offline transport controls. No account, browser, network or saved credentials."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from click.testing import CliRunner

from gflow import _stats, auth
from gflow._rpc import FlowHttpRpc
from gflow.cli.main import cli
from gflow.client import FlowClient
from gflow.exceptions import AuthError
from gflow.mcp.server import _ClientManager, create_server


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch, disable_usage_history):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.setenv("GFLOW_PROFILE", "test")
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request",
                        AsyncMock(side_effect=AssertionError("unexpected HTTP")))


@pytest.mark.parametrize("keep,recover", [(0, 0), (0, 1), (1, 0), (1, 1)])
async def test_cli_and_mcp_local_status(monkeypatch, keep, recover):
    monkeypatch.setenv("GFLOW_KEEPALIVE", str(keep))
    monkeypatch.setenv("GFLOW_AUTO_RECOVER", str(recover))
    result = CliRunner().invoke(cli, ["--json", "mcp", "status"])
    assert json.loads(result.output)["cli_session_policy"] == {
        "keepalive": bool(keep), "auto_recover": bool(recover)}
    factory = Mock(side_effect=AssertionError("local inspection opened a session"))
    server = create_server(client_factory=factory, keepalive_interval=540)
    status = await (await server.get_tool("flow_scheduler_status")).fn()
    renewal = status["session_renewal"]
    assert renewal["enabled"] is bool(keep)
    assert renewal["auto_recover"] is bool(recover)
    assert renewal["interval_seconds"] == 540 * keep
    factory.assert_not_called()


async def test_default_no_rotation_or_missing_session_repair(tmp_path):
    factory = Mock()
    manager = _ClientManager(factory, keepalive_interval=540)
    manager.start_background_keepalive()
    assert manager._keepalive_task is None
    await manager._run_single_rotation()
    factory.assert_not_called()
    path = tmp_path / "missing"
    assert await auth.rotate_google_cookies(path, source_jar=httpx.Cookies()) is None
    with pytest.raises(AuthError):
        FlowClient.from_storage(storage_path=path)
    with pytest.raises(AuthError, match="disabled"):
        await auth.recover_google_session(profile="test", storage_path=path)
    assert not path.exists()


async def test_background_expiry_ends_keepalive_loop(monkeypatch):
    monkeypatch.setenv("GFLOW_KEEPALIVE", "1")
    client = SimpleNamespace(__aenter__=AsyncMock(), keepalive_rotate=AsyncMock(side_effect=AuthError("expired")))
    manager = _ClientManager(lambda: client, keepalive_interval=540)
    manager.start_background_keepalive()
    await asyncio.wait_for(manager._keepalive_task, timeout=1)
    client.keepalive_rotate.assert_awaited_once()
    assert manager.renewal_telemetry()["next_scheduled_rotation_at"] is None
    assert manager.renewal_telemetry()["last_rotation_status"] == "auth_expired"


async def test_recovery_without_rotation_and_legacy_veto(monkeypatch, tmp_path):
    monkeypatch.setenv("GFLOW_AUTO_RECOVER", "1")
    monkeypatch.setenv("GFLOW_DISABLE_SIBLING_AUTH_SYNC", "1")
    jar = httpx.Cookies()
    path = tmp_path / "state"
    path.touch()
    rotate = AsyncMock()
    monkeypatch.setattr(auth, "rotate_google_cookies", rotate)
    monkeypatch.setattr(auth, "load_cookies_from_storage", lambda _: jar)
    monkeypatch.setattr(auth, "_verify_jar_against_flow", AsyncMock(side_effect=[False, True]))
    monkeypatch.setattr(auth, "_remint_from_browser_profile", AsyncMock(return_value=jar))
    assert await auth.recover_google_session(profile="test", storage_path=path) is jar
    rotate.assert_not_awaited()
    monkeypatch.setenv("GFLOW_DISABLE_AUTO_RENEW", "1")
    with pytest.raises(AuthError, match="disabled"):
        await auth.recover_google_session(profile="test", storage_path=path)


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("upload", [False, True])
async def test_default_no_auth_replay(monkeypatch, upload, status):
    recover = AsyncMock()
    rpc = FlowHttpRpc(httpx.Cookies(), on_auth_expired=recover)
    wiz = SimpleNamespace(xsrf_token="x", session_id="s", build_label="b")
    monkeypatch.setattr(rpc, "bootstrap", AsyncMock(return_value=wiz))
    post = AsyncMock(return_value=httpx.Response(status))
    monkeypatch.setattr(rpc._client, "post", post)
    try:
        with pytest.raises(AuthError):
            if upload:
                await rpc.upload_video_scotty("project", b"fake")
            else:
                await rpc.call("rpc", [])
        post.assert_awaited_once()
        rpc.bootstrap.assert_awaited_once()
        recover.assert_not_awaited()
    finally:
        await rpc.close()


@pytest.mark.parametrize("stats", [False, True])
async def test_request_history_and_no_browser_replay(tmp_path, monkeypatch, stats):
    monkeypatch.setenv("GFLOW_STATS", str(int(stats)))
    rpc = FlowHttpRpc(httpx.Cookies())
    client = FlowClient(rpc, storage_state_path=tmp_path / "fake", profile="test", min_mutation_interval=0)
    recover = AsyncMock()
    monkeypatch.setattr(client, "_recover_session", recover)
    rpc._on_auth_expired = recover
    page = SimpleNamespace(evaluate=AsyncMock(return_value={"status": 401, "text": "private"}))
    monkeypatch.setattr(client._recaptcha, "_ensure_page", AsyncMock(return_value=page))
    monkeypatch.setattr(client._recaptcha, "_mint_unlocked", AsyncMock(return_value="private"))
    send = AsyncMock(side_effect=[httpx.Response(302, headers={"location": "/private"}),
                                 httpx.Response(200, text="login")])
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    try:
        with pytest.raises(AuthError):
            await rpc.bootstrap()
        assert send.await_count == 2
        with pytest.raises(AuthError):
            await client._call_guarded("IMAGE_GENERATION", "private", lambda _: ("rpc", ["private"]))
        page.evaluate.assert_awaited_once()
        recover.assert_not_awaited()
        for _ in range(100):
            report = _stats.report("test")
            if not stats or report.get("events", {}).get("request_browser_guarded"):
                break
            await asyncio.sleep(0.01)
        if stats:
            assert report["events"] == {"request_httpx_read": 2, "request_browser_guarded": 1}
            assert "private" not in json.dumps(report)
        else:
            assert report["status"] == "disabled"
    finally:
        await client.close()


async def test_rotation_rejection_is_logged_without_repair(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_KEEPALIVE", "1")
    monkeypatch.setenv("GFLOW_STATS", "1")
    path = tmp_path / "fake"
    path.touch()
    monkeypatch.setattr(auth, "load_cookies_from_storage", lambda _: httpx.Cookies({"SID": "fake"}))
    send = AsyncMock(return_value=httpx.Response(401))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    recover = AsyncMock()
    monkeypatch.setattr("gflow.client.recover_google_session", recover)
    client = FlowClient(FlowHttpRpc(httpx.Cookies()), storage_state_path=path, profile="test")
    try:
        with pytest.raises(AuthError):
            await client.keepalive_rotate(min_fresh_age_seconds=0)
        send.assert_awaited_once()
        recover.assert_not_awaited()
        for _ in range(100):
            if _stats.report("test").get("events", {}).get("request_httpx_rotate"):
                break
            await asyncio.sleep(0.01)
        assert _stats.report("test")["events"] == {"request_httpx_rotate": 1}
    finally:
        await client.close()


async def test_mcp_picks_up_manual_login_on_next_call(tmp_path, monkeypatch):
    from fastmcp.exceptions import ToolError

    path = tmp_path / "login.json"
    monkeypatch.setenv("GFLOW_STORAGE_STATE", str(path))

    def login(value):
        replacement = tmp_path / "new.json"
        replacement.write_text(json.dumps({"cookies": [
            {"name": name, "value": value, "domain": ".google.com", "path": "/"}
            for name in auth.REQUIRED_AUTH_COOKIES
        ]}))
        replacement.replace(path)

    login("old")
    server = create_server(profile="test")
    tool = await server.get_tool("flow_project_list")
    seen = []

    async def send(self, request):
        fresh = "SID=new" in request.headers.get("cookie", "")
        seen.append((request.method, fresh))
        if request.method == "GET":
            return httpx.Response(200, text='{"SNlM0e":"x","cfb2h":"b"}')
        return httpx.Response(200 if fresh else 401, text="mock")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    monkeypatch.setattr(FlowHttpRpc, "_parse_batchexecute", staticmethod(lambda *_: []))
    async with server._lifespan_manager():
        with pytest.raises(ToolError, match="AUTH_EXPIRED"):
            await tool.fn()
        assert seen == [("GET", False), ("POST", False)]
        path.unlink()
        with pytest.raises(ToolError, match="AUTH_EXPIRED"):
            await tool.fn()
        assert len(seen) == 2
        login("old")
        with pytest.raises(ToolError, match="AUTH_EXPIRED"):
            await tool.fn()
        login("new")
        assert (await tool.fn())["count"] == 0
        assert (await tool.fn())["count"] == 0
        assert seen[2:] == [("GET", False), ("POST", False),
                            ("GET", True), ("POST", True), ("POST", True)]


def test_guarded_history_across_days(monkeypatch):
    import sqlite3
    from datetime import date, datetime

    monkeypatch.setenv("GFLOW_STATS", "1")
    start = datetime.combine(date.today(), datetime.min.time()).timestamp()
    path = _stats._path("test")
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.executescript(_stats._SCHEMA)
        db.executemany("INSERT INTO events VALUES(?,?,NULL)", [
            (start-800, "session_login"), (start-650, "request_browser_guarded"),
            (start-602, "session_verified"), (start-600, "recovery_disk"),
            (start, "guarded_mcp_idle"), (start+1, "guarded_mcp_scheduled"),
            (start+2, "recovery_browser"), (start+2, "request_browser_guarded"),
            (start+2, "session_rotate")])
    db.close()
    report = _stats.report("test")
    latest, middle, first = report["guarded_writes"]
    assert first["session_update"] == "login" and first["session_update_age_seconds"] == 800
    assert first["httpx_verify_age_seconds"] == 602
    assert first["previous_write_age_seconds"] == 650
    assert first["recovery_within_600s"] is True and first["recovery_route"] == "disk"
    assert middle["recovery_within_600s"] is False
    assert latest["session_update"] == latest["recovery_route"] == "browser"
    assert [r["mcp_keepalive_scheduled"] for r in (latest, middle, first)] == [None, True, False]
    assert report["events"]["request_browser_guarded"] == 3
    assert _stats.report("other")["guarded_writes"] == []
    assert _stats.report("test", offset=1)["guarded_writes"][0]["previous_write_age_seconds"] is None


async def test_write_reports_actual_task_not_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_KEEPALIVE", "1")
    monkeypatch.setenv("GFLOW_STATS", "1")
    client = FlowClient(FlowHttpRpc(httpx.Cookies()), storage_state_path=tmp_path/"fake", profile="test")
    client._rpc.bootstrap = AsyncMock()
    manager = _ClientManager(lambda: client, keepalive_interval=540)
    manager._run_single_rotation = AsyncMock()
    await manager.get()
    provider = client._recaptcha
    assert provider._guarded_event() == "guarded_mcp_idle"
    try:
        manager.start_background_keepalive()
        page = SimpleNamespace(evaluate=AsyncMock(return_value={"status": 401, "text": "private"}))
        monkeypatch.setattr(provider, "_ensure_page", AsyncMock(return_value=page))
        monkeypatch.setattr(provider, "_mint_unlocked", AsyncMock(return_value="private"))
        with pytest.raises(AuthError):
            await client._call_guarded("IMAGE_GENERATION", "private", lambda _: ("rpc", ["private"]))
        for _ in range(100):
            report = _stats.report("test")
            if report.get("guarded_writes"):
                break
            await asyncio.sleep(.01)
        row = report["guarded_writes"][0]
        assert row["mcp_keepalive_scheduled"] is True
        assert row["recovery_within_600s"] is row["session_update"] is None
        assert "private" not in json.dumps(report)
        page.evaluate.assert_awaited_once()
    finally:
        await manager.close()
    assert provider._guarded_event() == "guarded_mcp_idle"


@pytest.mark.parametrize("scheduled", [None, False, True])
async def test_image_upload_classified_at_dispatch_even_on_lost_result(tmp_path, monkeypatch, scheduled):
    from _stats_support import settled_report

    monkeypatch.setenv("GFLOW_STATS", "1")
    client = FlowClient(FlowHttpRpc(httpx.Cookies()), storage_state_path=tmp_path/"fake", profile="test")
    client.resolve_project_id = AsyncMock(return_value="private-project")
    page = SimpleNamespace(evaluate=AsyncMock(return_value={"status": 401, "text": "private"}))
    provider = client._recaptcha
    if scheduled is not None:
        provider.mcp_keepalive_scheduled = lambda: scheduled
    monkeypatch.setattr(provider, "_ensure_page", AsyncMock(return_value=page))
    monkeypatch.setattr(provider, "_mint_unlocked", AsyncMock(return_value="private"))
    monkeypatch.setenv("GFLOW_AUTO_RECOVER", "0")
    try:
        with pytest.raises(AuthError):
            await client.upload_image(None, b"private", file_name="private.png")
        page.evaluate.assert_awaited_once()
        report = settled_report("test")
        assert report["attempts"] == 0 and report["events"] == {"request_browser_guarded": 1}
        assert report["guarded_writes"][0]["operation"] == "upload_image"
        data = _stats.report("test", diagnostic=True)
        assert data["upload_attempts"] == {"upload_image": 1, "upload_video": 0}
        write, = data["guarded_writes"]
        assert write["operation"] == "upload_image" and write["mcp_keepalive_scheduled"] is scheduled
        assert write["outcome"] is write["expected_quote_checked"] is None
        assert "private" not in json.dumps([data, report])
    finally:
        await client.close()
