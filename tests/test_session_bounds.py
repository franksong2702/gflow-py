import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from gflow._rpc import FlowHttpRpc
from gflow.exceptions import AuthError, RateLimitedError, RpcError


@pytest.mark.parametrize("upload", [True, False])
@pytest.mark.parametrize("retry", [True, False])
async def test_repeated_401_is_bounded(monkeypatch, upload, retry):
    monkeypatch.setenv("GFLOW_AUTO_RECOVER", "1")
    recover = AsyncMock(return_value=httpx.Cookies())
    rpc = FlowHttpRpc(httpx.Cookies(), on_auth_expired=recover)
    wiz = SimpleNamespace(xsrf_token="test", session_id="s", build_label="b")
    monkeypatch.setattr(rpc, "bootstrap", AsyncMock(return_value=wiz))
    monkeypatch.setattr(rpc, "replace_cookies", AsyncMock())
    post = AsyncMock(side_effect=[httpx.Response(401)] * 4)
    monkeypatch.setattr(rpc._client, "post", post)
    try:
        with pytest.raises(AuthError):
            if upload:
                await rpc.upload_video_scotty("p", b"test", retry_on_xsrf=retry)
            else:
                await rpc.call("test", [], retry_on_xsrf=retry)
        assert post.await_count == 1 + int(retry)
        recover.assert_not_awaited()
    finally:
        await rpc.close()


@pytest.mark.parametrize("status,error", [(429, RateLimitedError), (503, RpcError)])
async def test_bootstrap_upstream_stop_is_not_login_expiry(monkeypatch, status, error):
    recover = AsyncMock(side_effect=AssertionError("unexpected session recovery"))
    rpc = FlowHttpRpc(httpx.Cookies(), on_auth_expired=recover)
    response = httpx.Response(
        status, request=httpx.Request("GET", "https://example.test")
    )
    monkeypatch.setattr(rpc._client, "get", AsyncMock(return_value=response))
    try:
        with pytest.raises(error):
            await rpc.bootstrap()
        recover.assert_not_awaited()
    finally:
        await rpc.close()


async def test_foreground_excludes_other_client_renewal(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_KEEPALIVE", "1")
    monkeypatch.setenv("GFLOW_AUTO_RECOVER", "1")
    from gflow.client import FlowClient
    from gflow.exceptions import ProfileLockedError

    path = tmp_path / "storage_state.json"
    cli = FlowClient(AsyncMock(), storage_state_path=path)
    mcp = FlowClient(AsyncMock(), storage_state_path=path)
    rotate = AsyncMock(return_value=httpx.Cookies())
    monkeypatch.setattr("gflow.client.rotate_google_cookies", rotate)
    monkeypatch.setattr(
        "gflow.client.recover_google_session", AsyncMock(return_value=httpx.Cookies())
    )

    async def during_request(**kwargs):
        assert not await mcp.keepalive_rotate()
        rotate.assert_not_awaited()
        with pytest.raises(ProfileLockedError):
            await mcp._recover_session()
        raise asyncio.CancelledError

    monkeypatch.setattr(cli._recaptcha, "_ensure_page", during_request)
    with pytest.raises(asyncio.CancelledError):
        await cli._recaptcha.call_guarded_rpc("test", "p", lambda _: ("rpc", []))
    assert await mcp.keepalive_rotate()
    rotate.assert_awaited_once()


async def test_rotation_does_not_overwrite_new_login(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_KEEPALIVE", "1")
    from gflow.auth import rotate_google_cookies

    path = tmp_path / "storage_state.json"
    path.write_text("old")
    jar = httpx.Cookies({"SID": "new"})
    from unittest.mock import Mock

    merge = Mock()
    monkeypatch.setattr("gflow.auth._merge_jar_into_storage_file", merge)
    monkeypatch.setattr("gflow.auth.load_cookies_from_storage", lambda p: jar)

    async def post(*args, **kwargs):
        path.write_text("new session")
        return httpx.Response(200)

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    assert (
        await rotate_google_cookies(path, source_jar=httpx.Cookies({"SID": "old"}))
        is jar
    )
    merge.assert_not_called()


@pytest.mark.skipif(os.name != "posix", reason="requires flock")
async def test_keepalive_defers_across_processes(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_KEEPALIVE", "1")
    import sys
    from gflow.client import FlowClient

    path = tmp_path / "storage_state.json"
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import sys; from pathlib import Path; from gflow._lease import ProfileLease; "
        "lease = ProfileLease(Path(sys.argv[1]), purpose='session-login').acquire(); "
        "print('ready', flush=True); sys.stdin.read(); lease.release()",
        str(path),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    rotate = AsyncMock(return_value=httpx.Cookies())
    monkeypatch.setattr("gflow.client.rotate_google_cookies", rotate)
    mcp = FlowClient(AsyncMock(), storage_state_path=path)
    try:
        assert (
            child.stdout
            and await asyncio.wait_for(child.stdout.readline(), 10) == b"ready\n"
        )
        assert not await mcp.keepalive_rotate()
        rotate.assert_not_awaited()
    finally:
        assert child.stdin
        child.stdin.close()
        await child.wait()
    assert await mcp.keepalive_rotate()


async def test_throttled_rotation_stops_before_other_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_KEEPALIVE", "1")
    monkeypatch.setenv("GFLOW_AUTO_RECOVER", "1")
    from gflow import auth

    path = tmp_path / "session"
    path.touch()
    monkeypatch.delenv("GFLOW_DISABLE_AUTO_RENEW", raising=False)
    monkeypatch.setattr(
        auth, "load_cookies_from_storage", lambda p: httpx.Cookies({"SID": "test"})
    )
    monkeypatch.setattr(auth, "_verify_jar_against_flow", AsyncMock(return_value=False))
    monkeypatch.setattr(auth, "_remint_from_browser_profile", AsyncMock())
    post = AsyncMock(return_value=httpx.Response(429, headers={"Retry-After": "60"}))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    for _ in range(2):
        with pytest.raises(RateLimitedError):
            await auth.recover_google_session(profile="fake", storage_path=path)
    post.assert_awaited_once()
    auth._remint_from_browser_profile.assert_not_awaited()
