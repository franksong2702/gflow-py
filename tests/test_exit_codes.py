"""Pin the CLI's stable exit codes (issue #16).

Agents and scripts branch on these values, so they are public API: a change here
must be deliberate and noted in the changelog.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from gflow.cli.main import CliState, cli
from gflow.exceptions import (
    ERR_INTERNAL,
    ERR_RISK_CHALLENGED,
    EXIT_CODES,
    AuthError,
    CreditCapExceededError,
    GenerationError,
    GFlowError,
    NotFoundError,
    ProfileLockedError,
    QuotaExceededError,
    RateLimitedError,
    RiskChallengedError,
    RpcError,
    ValidationError,
    exit_code_for,
)

EXPECTED = {
    ValidationError: 2,
    CreditCapExceededError: 2,
    AuthError: 3,
    QuotaExceededError: 4,
    RateLimitedError: 5,
    ProfileLockedError: 5,
    RiskChallengedError: 6,
    NotFoundError: 7,
    RpcError: 8,
    GenerationError: 8,
    GFlowError: 8,
}


@pytest.mark.parametrize(("cls", "code"), list(EXPECTED.items()), ids=lambda v: getattr(v, "__name__", str(v)))
def test_exception_class_exit_code_is_pinned(cls: type[GFlowError], code: int) -> None:
    assert cls("boom").exit_code == code


def test_exit_code_follows_runtime_error_code_override() -> None:
    # RPC failures are reclassified at runtime (e.g. a reCAPTCHA risk verdict).
    exc = RpcError("risk", rpc_id="abc", error_code=ERR_RISK_CHALLENGED, retriable=False)
    assert exc.exit_code == 6


def test_exit_codes_are_unique_and_unknown_maps_to_internal() -> None:
    assert len(set(EXIT_CODES.values())) == len(EXIT_CODES)
    assert exit_code_for("SOMETHING_NEW") == 1
    assert EXIT_CODES[ERR_INTERNAL] == 1


class _Boom:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc

    async def __aenter__(self) -> _Boom:
        raise self.exc

    async def __aexit__(self, *args: Any) -> None:
        return None


def _invoke(monkeypatch, tmp_path: Path, exc: BaseException, *args: str):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("GFLOW_DEBUG", raising=False)
    monkeypatch.setattr(CliState, "make_client", lambda self: _Boom(exc))
    return CliRunner().invoke(cli, [*args, "usage"])


@pytest.mark.parametrize(("exc", "code"), [(AuthError("expired"), 3), (RiskChallengedError("risk"), 6)])
def test_cli_exits_with_mapped_code(monkeypatch, tmp_path: Path, exc: GFlowError, code: int) -> None:
    res = _invoke(monkeypatch, tmp_path, exc, "--json")
    assert res.exit_code == code, res.output
    assert json.loads(res.output)["error_code"] == exc.error_code


def test_cli_json_mode_wraps_unexpected_exception(monkeypatch, tmp_path: Path) -> None:
    res = _invoke(monkeypatch, tmp_path, RuntimeError("kaboom"), "--json")
    assert res.exit_code == 1
    payload = json.loads(res.output)
    assert payload["ok"] is False
    assert payload["error_code"] == ERR_INTERNAL
    assert "RuntimeError: kaboom" in payload["error"]["message"]


def test_cli_text_mode_unexpected_exception_has_no_traceback(monkeypatch, tmp_path: Path) -> None:
    res = _invoke(monkeypatch, tmp_path, RuntimeError("kaboom"))
    assert res.exit_code == 1
    assert "Traceback" not in res.output
