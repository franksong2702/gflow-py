"""Structured exceptions and canonical MCP error codes for gflow-py."""

from __future__ import annotations

import math
import time
from email.utils import parsedate_to_datetime
from typing import Any

# Canonical machine-readable error codes (aligned with remote MCP connector spec)
ERR_AUTH_EXPIRED = "AUTH_EXPIRED"
ERR_QUOTA_EXCEEDED = "QUOTA_EXCEEDED"
ERR_INVALID_INPUT = "INVALID_INPUT"
ERR_RATE_LIMITED = "RATE_LIMITED"
ERR_RISK_CHALLENGED = "RISK_CHALLENGED"
ERR_UPSTREAM_ERROR = "UPSTREAM_ERROR"
ERR_NOT_FOUND = "NOT_FOUND"
ERR_INTERNAL = "INTERNAL"

# Stable CLI process exit status per error code. Agents and shell scripts branch on
# these, so treat the values as public API: never renumber, only append.
EXIT_OK = 0
EXIT_INTERNAL = 1
EXIT_CODES: dict[str, int] = {
    ERR_INVALID_INPUT: 2,  # same as click usage errors
    ERR_AUTH_EXPIRED: 3,
    ERR_QUOTA_EXCEEDED: 4,
    ERR_RATE_LIMITED: 5,
    ERR_RISK_CHALLENGED: 6,
    ERR_NOT_FOUND: 7,
    ERR_UPSTREAM_ERROR: 8,
    ERR_INTERNAL: EXIT_INTERNAL,
}


def exit_code_for(error_code: str) -> int:
    """Return the CLI exit status for a canonical error code (unknown codes map to 1)."""
    return EXIT_CODES.get(error_code, EXIT_INTERNAL)


class GFlowError(Exception):
    """Base exception for all gflow-py errors with structured MCP error metadata."""

    error_code: str = ERR_UPSTREAM_ERROR
    retriable: bool = True
    charged: str = "maybe"  # "no" | "maybe" | "yes"
    next_action: str = "retry"  # "retry" | "retry_after" | "wait" | "reauth" | "fix_input" | "reconcile" | "none"

    def __init__(
        self,
        message: str,
        *,
        error_code: str | None = None,
        retriable: bool | None = None,
        charged: str | None = None,
        next_action: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        if error_code is not None:
            self.error_code = error_code
        if retriable is not None:
            self.retriable = retriable
        if charged is not None:
            self.charged = charged
        if next_action is not None:
            self.next_action = next_action
        elif retriable is False and self.next_action in ("retry", "retry_after"):
            self.next_action = "none" if self.charged == "no" else "reconcile"
        self.details: dict[str, Any] = details or {}

    @property
    def exit_code(self) -> int:
        """CLI exit status, derived from ``error_code`` (see ``EXIT_CODES``)."""
        return exit_code_for(self.error_code)

    def to_error_payload(self) -> dict[str, Any]:
        error_obj: dict[str, Any] = {
            "code": self.error_code,
            "message": str(self),
            "retriable": self.retriable,
            "charged": self.charged,
            "next_action": self.next_action,
        }
        if self.details:
            error_obj["details"] = self.details
        return {
            "ok": False,
            "error_code": self.error_code,
            "error": error_obj,
        }


class AuthError(GFlowError):
    """Google session is missing, expired, and automatic renewal could not recover it."""

    error_code = ERR_AUTH_EXPIRED
    retriable = False
    charged = "no"
    next_action = "reauth"


class QuotaExceededError(GFlowError):
    """Google Flow AI credits or account quota are exhausted."""

    error_code = ERR_QUOTA_EXCEEDED
    retriable = False
    charged = "no"
    next_action = "wait"


class ValidationError(GFlowError):
    """Caller supplied invalid parameters, unsupported media format/size, or policy-blocked prompt."""

    error_code = ERR_INVALID_INPUT
    retriable = False
    charged = "no"
    next_action = "fix_input"


class VideoShapeError(ValidationError):
    """Invalid for a new dispatch, but does not invalidate stored jobs."""


class NotFoundError(GFlowError):
    """Requested project, scene, job_id, or media_id does not exist."""

    error_code = ERR_NOT_FOUND
    retriable = False
    charged = "no"
    next_action = "fix_input"


class RateLimitedError(GFlowError):
    """Too many concurrent or rapid requests; back off and retry."""

    error_code = ERR_RATE_LIMITED
    retriable = True
    charged = "no"
    next_action = "retry_after"

    @classmethod
    def from_http(cls, rpc_id: str, retry_after: str | None) -> RateLimitedError:
        """Preserve both HTTP delay-seconds and HTTP-date forms of Retry-After."""
        details: dict[str, Any] = {}
        if retry_after:
            try:
                value = retry_after.strip()
                # Bound untrusted header text in diagnostics, including parse failures.
                details["retry_after_raw"] = value[:128]
                if value.isdecimal() and len(value) <= 15:
                    seconds = int(value)
                else:
                    seconds = math.ceil(parsedate_to_datetime(value).timestamp() - time.time())
                details["retry_after_seconds"] = max(1, seconds)
            except (TypeError, ValueError, OverflowError, OSError):
                pass
        return cls(f"Google Flow rate-limited RPC {rpc_id} (HTTP 429).", details=details)


class ProfileLockedError(RateLimitedError):
    """Another process or in-process session currently holds the browser_profile lease."""

    error_code = ERR_RATE_LIMITED
    retriable = True
    charged = "no"
    next_action = "retry_after"


class CreditCapExceededError(ValidationError):
    """Estimated operation credit cost exceeds the caller's configured max_credits budget."""

    error_code = ERR_INVALID_INPUT
    retriable = False
    charged = "no"
    next_action = "fix_input"


class RiskChallengedError(GFlowError):
    """Google Flow flagged unusual automated activity or account risk; stop automated retries immediately."""

    error_code = ERR_RISK_CHALLENGED
    retriable = False
    charged = "no"
    next_action = "wait"


class RpcError(GFlowError):
    """An upstream Google Flow batchexecute RPC failed."""

    error_code = ERR_UPSTREAM_ERROR
    retriable = True
    charged = "maybe"
    next_action = "retry"

    def __init__(
        self,
        message: str,
        *,
        rpc_id: str | None = None,
        code: int | None = None,
        error_code: str | None = None,
        retriable: bool | None = None,
        charged: str | None = None,
        next_action: str | None = None,
    ) -> None:
        details: dict[str, Any] = {}
        if rpc_id is not None:
            details["rpc_id"] = rpc_id
        if code is not None:
            details["upstream_code"] = code
        super().__init__(
            message,
            error_code=error_code,
            retriable=retriable,
            charged=charged,
            next_action=next_action,
            details=details,
        )
        self.rpc_id = rpc_id
        self.code = code


class GenerationError(GFlowError):
    """Media generation or Scene Builder export failed."""

    error_code = ERR_UPSTREAM_ERROR
    retriable = True
    charged = "maybe"
    next_action = "reconcile"
