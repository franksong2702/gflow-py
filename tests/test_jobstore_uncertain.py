"""An unknown submission outcome must keep its idempotency key claimed.

Before this fix, `JobStore.submit_or_reuse` stored nothing when `submit_fn` raised. After an
ambiguous failure (`charged=maybe`, `next_action=reconcile`), an agent retrying with the same
`idempotency_key` therefore submitted the paid request a second time.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from gflow.exceptions import GenerationError, GFlowError, RateLimitedError, RpcError, ValidationError
from gflow.mcp._jobs import UNCERTAIN_STATUS, JobStore


class _Submitter:
    def __init__(self, *outcomes: Any) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    async def __call__(self, job_id: str) -> dict[str, Any]:
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _ambiguous() -> RpcError:
    return RpcError("Submission outcome unknown.", retriable=False, charged="maybe", next_action="reconcile")


async def _submit(store: JobStore, fn: _Submitter, key: str = "shot-1", fp: str = "fp") -> tuple[dict, bool]:
    return await store.submit_or_reuse(op="generate_video", idempotency_key=key, submit_fn=fn, params_fingerprint=fp)


@pytest.mark.parametrize("error", [_ambiguous(), GenerationError("timed out after submit")])
async def test_same_key_does_not_resubmit_after_unknown_outcome(tmp_path: Path, error: GFlowError) -> None:
    store = JobStore(tmp_path / "jobs.json")
    fn = _Submitter(error, {"media_ids": ["m1"], "status": "running"})

    with pytest.raises(GFlowError):
        await _submit(store, fn)
    with pytest.raises(GFlowError) as again:
        await _submit(store, fn)

    assert fn.calls == 1
    payload = again.value.to_error_payload()["error"]
    assert payload["next_action"] == "reconcile"
    assert payload["charged"] == "maybe"
    assert payload["retriable"] is False
    record = store.lookup(idempotency_key="shot-1")
    assert record["status"] == UNCERTAIN_STATUS
    assert payload["details"]["job_id"] == record["job_id"]


async def test_uncertain_claim_survives_restart(tmp_path: Path) -> None:
    path = tmp_path / "jobs.json"
    fn = _Submitter(_ambiguous(), {"media_ids": ["m1"]})
    with pytest.raises(GFlowError):
        await _submit(JobStore(path), fn)
    with pytest.raises(GFlowError):
        await _submit(JobStore(path), fn)
    assert fn.calls == 1


async def test_new_key_can_resubmit_after_reconciling(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "jobs.json")
    fn = _Submitter(_ambiguous(), {"media_ids": ["m2"], "status": "running"})
    with pytest.raises(GFlowError):
        await _submit(store, fn)
    record, replayed = await _submit(store, fn, key="shot-1-retry")
    assert (record["media_ids"], replayed, fn.calls) == (["m2"], False, 2)


@pytest.mark.parametrize(
    "error",
    [
        RateLimitedError("429"),
        ValidationError("bad prompt"),
        RpcError("503 before dispatch", retriable=True, charged="no", next_action="retry"),
    ],
)
async def test_definite_failures_leave_key_free_for_retry(tmp_path: Path, error: GFlowError) -> None:
    store = JobStore(tmp_path / "jobs.json")
    fn = _Submitter(error, {"media_ids": ["m1"], "status": "running"})
    with pytest.raises(type(error)):
        await _submit(store, fn)
    record, replayed = await _submit(store, fn)
    assert (record["media_ids"], replayed, fn.calls) == (["m1"], False, 2)


async def test_changed_parameters_on_uncertain_key_still_fail_as_invalid_input(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "jobs.json")
    fn = _Submitter(_ambiguous())
    with pytest.raises(GFlowError):
        await _submit(store, fn)
    with pytest.raises(ValidationError):
        await _submit(store, fn, fp="other-params")
    assert fn.calls == 1


async def test_poll_by_key_returns_uncertain_record_without_polling(tmp_path: Path, monkeypatch) -> None:
    from gflow.mcp.server import create_server

    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "home"))
    store = JobStore(tmp_path / "jobs.json")
    with pytest.raises(GFlowError):
        await _submit(store, _Submitter(_ambiguous()))

    class _NoNetworkClient:
        async def __aenter__(self) -> _NoNetworkClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def poll_media(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("must not poll an uncertain submission")

    server = create_server(client_factory=_NoNetworkClient, job_store=store)
    poll = (await server.get_tool("flow_poll_media")).fn
    result = await poll(idempotency_key="shot-1")
    assert result["status"] == UNCERTAIN_STATUS
    assert result["next_action"] == "reconcile"
