"""Follow-ups from the #45 / #46 review.

1. A transient upstream failure (network error, 5xx) on the per-item detail request no longer
   aborts a poll: it counts as "not ready this round". Stop signals still propagate.
2. An outcome-unknown submission error keeps the RPC id and only the cause type.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gflow._recaptcha import RecaptchaTokenProvider
from gflow.client import FlowClient
from gflow.exceptions import (
    ERR_RISK_CHALLENGED,
    AuthError,
    GFlowError,
    RiskChallengedError,
    RpcError,
)
from gflow.types import MediaItem


def _client(monkeypatch, summaries, detail):
    """Fake FlowClient state: each poll round returns the next summary list."""
    rounds = iter(summaries)
    monkeypatch.setattr("gflow._client.video.parse_generation_response", lambda raw: next(rounds))
    fake = SimpleNamespace(_rpc=SimpleNamespace(call=AsyncMock(return_value=[])), get_media=detail)
    fake._poll_detail = lambda mid, cur: FlowClient._poll_detail(fake, mid, cur)  # bind the real helper
    return fake


def _transient() -> RpcError:
    return RpcError("HTTP 503", rpc_id="as29s", code=503, retriable=True)


@pytest.mark.parametrize("missing", [True, False])
async def test_transient_detail_error_counts_as_not_ready(monkeypatch, missing):
    summary = [] if missing else [MediaItem("m", None, status="running")]
    detail = AsyncMock(side_effect=_transient())
    rows = await FlowClient.poll_media(_client(monkeypatch, [summary], detail), ["m"])
    assert rows[0].status == "running"
    detail.assert_awaited_once_with("m")


async def test_wait_survives_a_transient_error_and_completes(monkeypatch):
    done = MediaItem("m", None, media_type="video", video_url="https://flow-content.google/v")
    detail = AsyncMock(side_effect=[_transient(), done])
    monkeypatch.setattr("gflow._client.video.asyncio.sleep", AsyncMock())
    client = _client(monkeypatch, [[MediaItem("m", None, status="running")]] * 2, detail)
    rows = await FlowClient.poll_media(client, ["m"], wait=True, poll_interval=0, timeout=60)
    assert rows[0].download_url == done.video_url
    assert detail.await_count == 2


@pytest.mark.parametrize(
    "error",
    [
        AuthError("expired"),
        RiskChallengedError("risk"),
        RpcError("risk verdict", rpc_id="as29s", error_code=ERR_RISK_CHALLENGED, retriable=False),
        RpcError("HTTP 400", rpc_id="as29s", code=400, retriable=False),
    ],
)
async def test_stop_signals_and_definite_errors_still_propagate(monkeypatch, error):
    detail = AsyncMock(side_effect=error)
    with pytest.raises(type(error)):
        await FlowClient.poll_media(_client(monkeypatch, [[]], detail), ["m"])


@pytest.fixture
def transport(tmp_path, monkeypatch):
    provider = RecaptchaTokenProvider(tmp_path / "unused.json", min_mutation_interval=0, idle_seconds=0)
    page = SimpleNamespace(evaluate=AsyncMock())
    monkeypatch.setattr(provider, "_ensure_page", AsyncMock(return_value=page))
    monkeypatch.setattr(provider, "_mint_unlocked", AsyncMock(return_value=None))
    monkeypatch.setattr("gflow._recaptcha.asyncio.sleep", AsyncMock())
    return provider, page


async def test_lost_response_error_keeps_rpc_id_and_cause(transport):
    provider, page = transport
    page.evaluate.side_effect = TimeoutError("socket closed after 30s")
    with pytest.raises(GFlowError) as exc:
        await provider.call_guarded_rpc("VIDEO_GENERATION", "p", lambda _: ("AbCdEf", []))
    details = exc.value.to_error_payload()["error"]["details"]
    assert details["rpc_id"] == "AbCdEf"
    assert details["action"] == "VIDEO_GENERATION"
    assert details["cause"] == "TimeoutError"
    assert "cause_message" not in details
    assert "socket closed" not in str(exc.value.to_error_payload())


async def test_uncertain_upstream_error_gets_rpc_id(transport):
    provider, page = transport
    page.evaluate.return_value = {"status": 503, "text": "unavailable"}
    with pytest.raises(GFlowError) as exc:
        await provider.call_guarded_rpc("IMAGE_GENERATION", "p", lambda _: ("XyZ123", []))
    error = exc.value.to_error_payload()["error"]
    assert error["next_action"] == "reconcile"
    assert error["details"]["rpc_id"] == "XyZ123"


async def test_poll_uses_private_error_for_classification_only(monkeypatch):
    failed = MediaItem("m", None, status="failed", error_message="UNUSUAL_ACTIVITY PRIVATE_CANARY")
    with pytest.raises(RiskChallengedError) as caught:
        await FlowClient.poll_media(_client(monkeypatch, [[failed]], AsyncMock()), ["m"])
    assert "PRIVATE_CANARY" not in str(caught.value.to_error_payload())
    assert caught.value.details["failed_media_ids"] == ["m"]


async def test_browser_preparation_does_not_echo_exception(transport):
    provider, _ = transport
    provider._mint_unlocked.side_effect = TimeoutError("PRIVATE_CANARY")
    with pytest.raises(GFlowError) as caught:
        await provider.get_token("IMAGE_GENERATION")
    assert "PRIVATE_CANARY" not in str(caught.value.to_error_payload())
    assert caught.value.details["cause"] == "TimeoutError"
