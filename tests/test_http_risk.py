import base64
import json
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from gflow import _stats
from gflow._proto import rpc_ids
from gflow._mcp_pause import PauseStore
from gflow._recaptcha import _parse_mutation_response
from gflow._rpc import FlowHttpRpc
from gflow.client import FlowClient
from gflow.exceptions import AuthError, GFlowError, RateLimitedError, RiskChallengedError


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
@pytest.mark.parametrize("encoding", ["numeric", "name", "protobuf"])
async def test_risk_always_stops_before_recovery(local, status, code, browser, encoding):
    client, page, rpc = local
    name = {49: "PUBLIC_ERROR_UNUSUAL_ACTIVITY", 50: "PUBLIC_ERROR_UNUSUAL_ACTIVITY_TOO_MUCH_TRAFFIC",
            76: "PUBLIC_ERROR_USER_BANNED"}[code]
    body = frame([code])
    if encoding != "numeric":
        encoded = base64.b64encode(bytes([10, len(name)]) + name.encode()).decode().rstrip("=")
        body = frame([name] if encoding == "name" else encoded, kind="type.googleapis.com/google.rpc.ErrorInfo")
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
    frame(["PUBLIC_ERROR_USER_BANNED"], kind="not.google.rpc.ErrorInfo"),
    frame(["PUBLIC_ERROR_USER_BANNED-extra"], kind="google.rpc.ErrorInfo"),
    frame(["PUBLIC_ERROR_USER_BANNED"], kind="google.rpc.ErrorInfo", rpc="other"),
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


def read_rows():
    path = _stats._path("local")
    writer = _stats._writer(path)
    # Writes finish on a background thread. A busy machine can need longer than counts() waits.
    deadline = time.monotonic() + 10
    while writer.counts()[0] and time.monotonic() < deadline:
        time.sleep(0.01)
    assert writer.counts() == (0, 0)
    with sqlite3.connect(path) as db:
        return db.execute("SELECT * FROM rpc_trace ORDER BY rowid").fetchall()


async def test_read_sequence_and_browser_stop(local, monkeypatch):
    client, page, rpc = local
    monkeypatch.setenv("GFLOW_STATS", "1")
    for op in (rpc_ids.RPC_GET_MEDIA, rpc_ids.RPC_MODELS, rpc_ids.RPC_CREDITS):
        rpc._client.post.return_value = httpx.Response(200, json=[["wrb.fr", op, "[]"]])
        await rpc.call(op, ["private-media"])
    op = rpc_ids.RPC_GENERATE_IMAGE
    page.evaluate.return_value = {"status": 403, "text": frame([49], rpc=op)}
    with pytest.raises(RiskChallengedError):
        await client._call_guarded("IMAGE_GENERATION", "private-project", lambda _: (op, ["private-prompt"]))
    rows = read_rows()
    assert len(rows) == 8 and len({r[1] for r in rows}) == 4
    assert [r[3] for r in rows[::2]] == ["get_media", "models", "credits", "generate_image"]
    assert all(r[2] == "httpx" for r in rows[:-2])
    assert rows[-1][2:] == ("browser", "generate_image", 1, "error", 403, "RISK_CHALLENGED", 49)
    assert "private" not in str(rows) and "secret" not in str(rows)


@pytest.mark.parametrize("browser", [True, False])
async def test_recovery_linked_only_within_one_call(local, monkeypatch, browser):
    client, page, rpc = local
    monkeypatch.setenv("GFLOW_STATS", "1")
    op = "private-unrecognized-id"
    success = json.dumps([["wrb.fr", op, "[]"]])
    if browser:
        page.evaluate.side_effect = [{"status": 401, "text": ""}, {"status": 200, "text": success}]
        await client._call_guarded("IMAGE_GENERATION", "p", lambda _: (op, []))
    else:
        rpc._client.post.side_effect = [httpx.Response(401), httpx.Response(200, text=success)]
        await rpc.call(op, [])
    rows = read_rows()
    assert len({r[1] for r in rows}) == 1 and op not in str(rows)
    assert [r[4:7] for r in rows] == [
        (1, "dispatch", None), (1, "error", 401), (1, "recover", 401),
        (2, "dispatch", None), (2, "ok", 200),
    ]


async def test_disabled_does_not_create_db(local):
    _, _, rpc = local
    rpc._client.post.return_value = httpx.Response(403, text=frame([49]))
    with pytest.raises(RiskChallengedError):
        await rpc.call("mock", [])
    assert not _stats._path("local").exists()
    assert PauseStore("local").active() == "risk"


def test_v2_upgrade_and_trace_expiry(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.setenv("GFLOW_STATS", "1")
    path = _stats._path("local")
    path.parent.mkdir(parents=True)
    old = time.time() - 10 * 86400
    with sqlite3.connect(path) as db:
        db.executescript(_stats._SCHEMA + "DROP TABLE rpc_trace; PRAGMA user_version=2;")
        db.execute("INSERT INTO events VALUES(?,?,?)", (old, "balance", 10))
    _stats.event("local", "test")
    assert read_rows() == []
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO rpc_trace(at) VALUES(?)", (old,))
    _stats._writer(path).next_purge = 0
    _stats.event("local", "test")
    assert read_rows() == []
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT balance FROM events WHERE kind='balance'").fetchone() == (10,)


async def test_transport_error_without_response_never_runs_auth_hook(local, monkeypatch):
    _, _, rpc = local
    monkeypatch.setenv("GFLOW_STATS", "1")
    rpc._on_auth_expired = AsyncMock()
    rpc._client.post.side_effect = AuthError("private-message")
    with pytest.raises(AuthError):
        await rpc.call("mock", [])
    rpc._on_auth_expired.assert_not_awaited()
    rows = read_rows()
    assert [r[5:7] for r in rows] == [("dispatch", None), ("error", None)]
    assert "private-message" not in str(rows)


@pytest.mark.parametrize("order", [True, False])
def test_conflicting_details_cannot_hide_explicit_risk(order):
    signals = [["google.rpc.ErrorInfo", ["PUBLIC_ERROR_USER_BANNED"]],
               ["PublicAitkError", [2]], ["google.rpc.ErrorInfo", ["UNKNOWN"]]]
    body = json.dumps([["wrb.fr", "mock", None, None, None, [16, None, signals if order else signals[::-1]]]])
    with pytest.raises(RiskChallengedError) as caught:
        _parse_mutation_response("mock", {"status": 403, "text": body})
    assert caught.value.details["public_error_code"] == 76


@pytest.mark.parametrize("browser", [True, False])
@pytest.mark.parametrize("status,signal", [
    (403, ["PublicAitkError", [49]]), (200, ["google.rpc.ErrorInfo", ["PUBLIC_ERROR_USER_BANNED"]]),
    (200, ["PublicAitkError", [2]]), (200, ["google.rpc.ErrorInfo", ["PRIVATE_CANARY"]]),
    (400, None), (503, None), (200, None),
])
async def test_no_raw_response_in_errors_or_traces(local, monkeypatch, browser, status, signal):
    from gflow.mcp._errors import exception_to_error_payload

    client, page, rpc = local
    monkeypatch.setenv("GFLOW_STATS", "1")
    secret = "PRIVATE_CANARY"
    body = json.dumps([["wrb.fr", "mock", None, None, None, [7, secret, [signal]]]]) if signal else secret
    with pytest.raises(GFlowError) as caught:
        if browser:
            page.evaluate.return_value = {"status": status, "text": body}
            await client._call_guarded("IMAGE_GENERATION", "p", lambda _: ("mock", []))
        else:
            rpc._client.post.return_value = httpx.Response(status, text=body)
            await rpc.call("mock", [])
    exc = caught.value
    assert secret not in json.dumps(exc.to_error_payload())
    assert secret not in json.dumps(exception_to_error_payload(exc))
    assert secret not in str(read_rows())


@pytest.mark.parametrize("status", [200, 403])
def test_later_matching_risk_precedes_authentication(status):
    first = ["wrb.fr", "mock", None, None, None, [16, "unauthenticated"]]
    risk = ["google.rpc.ErrorInfo", ["PUBLIC_ERROR_UNUSUAL_ACTIVITY"]]
    second = ["wrb.fr", "mock", None, None, None, [7, None, [risk]]]
    with pytest.raises(RiskChallengedError):
        _parse_mutation_response("mock", {"status": status, "text": json.dumps([first, second])})


@pytest.mark.parametrize("phase", ["start", "final", "network", "malformed", "invalid_status", "download"])
async def test_transfer_errors_exclude_body_and_signed_urls(local, phase):
    from gflow.mcp._errors import exception_to_error_payload

    _, _, rpc = local
    secret = "PRIVATE_CANARY"
    url = "https://example.invalid/?sig=" + secret
    start = httpx.Response(200, headers={"x-goog-upload-url": url, "x-goog-upload-status": "active"})
    error = httpx.Response(400, text=secret)
    rpc._client.post.side_effect = {
        "start": [error],
        "final": [start, error],
        "network": [start, httpx.ConnectError(url)],
        "malformed": [start, httpx.Response(200, text=secret)],
        "invalid_status": [httpx.Response(200, headers={"x-goog-upload-status": secret})],
        "download": [],
    }[phase]
    with pytest.raises(GFlowError) as caught:
        if phase == "download":
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(rpc._client, "get", AsyncMock(return_value=httpx.Response(404)))
                await rpc.download_bytes(url)
        else:
            await rpc.upload_video_scotty("p", b"fake")
    assert secret.lower() not in json.dumps(exception_to_error_payload(caught.value)).lower()


@pytest.mark.parametrize("operation", ["upload_image", "create_project"])
async def test_unexpected_success_payload_is_private(local, operation, monkeypatch):
    client, _, rpc = local
    secret = "PRIVATE_CANARY"
    monkeypatch.setattr(client, "resolve_project_id", AsyncMock(return_value="p"))
    monkeypatch.setattr(client, "_call_guarded", AsyncMock(return_value={"extra": secret}))
    monkeypatch.setattr(rpc, "call", AsyncMock(return_value={"extra": secret}))
    with pytest.raises(GFlowError) as caught:
        if operation == "upload_image":
            await client.upload_image("p", b"fake")
        else:
            await client.create_project("demo")
    assert secret not in json.dumps(caught.value.to_error_payload())
