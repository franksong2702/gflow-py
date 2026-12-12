"""An interrupted response does not establish that a mutation failed."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gflow._recaptcha import RecaptchaTokenProvider
from gflow.exceptions import GFlowError, RateLimitedError, RpcError


@pytest.fixture
def transport(tmp_path, monkeypatch):
    provider = RecaptchaTokenProvider(tmp_path / "unused.json", min_mutation_interval=0, idle_seconds=0)
    page = SimpleNamespace(evaluate=AsyncMock())
    monkeypatch.setattr(provider, "_ensure_page", AsyncMock(return_value=page))
    monkeypatch.setattr(provider, "_mint_unlocked", AsyncMock(return_value=None))
    monkeypatch.setattr("gflow._recaptcha.asyncio.sleep", AsyncMock())
    return provider, page


async def _submit(provider):
    return await provider.call_guarded_rpc("VIDEO_GENERATION", "p", lambda _: ("video", []))


@pytest.mark.parametrize("outcome", [
    TimeoutError("lost response"),
    GFlowError("transport failure"),
    {"status": 503, "text": "unavailable"},
    {"status": 200, "text": "broken response"},
])
async def test_ambiguous_dispatch_requires_reconciliation(transport, outcome):
    provider, page = transport
    page.evaluate.side_effect = [outcome, outcome]
    with pytest.raises(GFlowError) as exc:
        await _submit(provider)
    page.evaluate.assert_awaited_once()
    error = exc.value.to_error_payload()["error"]
    assert error["charged"] == "maybe"
    assert error["next_action"] == "reconcile"
    assert error["retriable"] is False


async def test_recover_before_dispatch_and_preserve_explicit_rate_limit(transport):
    provider, page = transport
    provider._ensure_page.side_effect = [RuntimeError("not ready"), page]
    page.evaluate.return_value = {"status": 429, "text": ""}
    with pytest.raises(RateLimitedError):
        await _submit(provider)
    assert provider._ensure_page.await_count == 2
    page.evaluate.assert_awaited_once()


async def test_failed_preparation_never_dispatched(transport):
    provider, page = transport
    provider._ensure_page.side_effect = RuntimeError("not ready")
    with pytest.raises(RpcError) as exc:
        await _submit(provider)
    page.evaluate.assert_not_awaited()
    assert exc.value.retriable and exc.value.charged == "no"
