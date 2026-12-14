import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from gflow._mcp_pause import PauseStore
from gflow._recaptcha import _parse_mutation_response
from gflow._rpc import FlowHttpRpc
from gflow.client import FlowClient
from gflow.exceptions import AuthError, RateLimitedError, RiskChallengedError


def frame(code, rpc="mock", kind="PublicAitkError"):
    return ")]}'\n40\n" + json.dumps([["wrb.fr", rpc, None, None, None, [7, None, [[kind, code]]]]])


@pytest.fixture
async def local(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.setenv("GFLOW_AUTO_RECOVER", "1")
    rpc = FlowHttpRpc(httpx.Cookies())
    client = FlowClient(rpc, profile="local", storage_state_path=tmp_path / "unused")
    page = SimpleNamespace(evaluate=AsyncMock())
    provider = client._recaptcha
    monkeypatch.setattr(provider, "_ensure_page", AsyncMock(return_value=page))
    monkeypatch.setattr(provider, "_mint_unlocked", AsyncMock(return_value=None))
    monkeypatch.setattr(provider, "_pace_unlocked", AsyncMock())
    monkeypatch.setattr(provider, "_schedule_idle_close", lambda: None)
    monkeypatch.setattr(client, "_recover_session", AsyncMock(return_value=httpx.Cookies()))
    monkeypatch.setattr(rpc, "replace_cookies", AsyncMock())
    monkeypatch.setattr(rpc, "bootstrap", AsyncMock(return_value=SimpleNamespace(
        xsrf_token="secret", session_id="hidden", build_label="b")))
    monkeypatch.setattr(rpc._client, "post", AsyncMock())
    try:
        yield client, page, rpc
    finally:
        await rpc.close()


@pytest.mark.parametrize("status", [200, 401, 403, 429, 503])
@pytest.mark.parametrize("code", [49, 50, 76])
@pytest.mark.parametrize("browser", [True, False])
async def test_risk_always_stops_before_recovery(local, status, code, browser):
    client, page, rpc = local
    body = frame([code])
    with pytest.raises(RiskChallengedError) as err:
        if browser:
            page.evaluate.return_value = {"status": status, "text": body}
            await client._call_guarded("IMAGE_GENERATION", "project", lambda _: ("mock", []))
        else:
            rpc._client.post.return_value = httpx.Response(status, text=body)
            await rpc.call("mock", [])
    assert err.value.details["public_error_code"] == code
    assert not err.value.retriable
    assert PauseStore("local").active() == "risk"
    assert page.evaluate.await_count + rpc._client.post.await_count == 1
    assert rpc.bootstrap.await_count == int(not browser)
    client._recover_session.assert_not_awaited()


@pytest.mark.parametrize("text", [
    "", "<html>49</html>", "PublicAitkError 49", frame([49], rpc="other"),
    frame([49], kind="NotPublicAitkError"), frame([12]), "[invalid",
    json.dumps([["wrb.fr", "mock", "49"]]),
])
@pytest.mark.parametrize("status,error", [(401, AuthError), (403, AuthError), (429, RateLimitedError)])
def test_http_fallback(text, status, error):
    with pytest.raises(error):
        _parse_mutation_response("mock", {"status": status, "text": text})


def test_encoded_risk():
    with pytest.raises(RiskChallengedError):
        _parse_mutation_response("mock", {"status": 403, "text": frame("CDE=")})
