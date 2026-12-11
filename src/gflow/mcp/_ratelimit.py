"""Token-bucket rate limiter for MCP generation tools to protect Google Flow accounts from WAF bursts."""

from __future__ import annotations

import asyncio
import math
import os
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from ..exceptions import GFlowError, RateLimitedError

RATE_LIMIT_CAPACITY_ENV = "GFLOW_MCP_RATE_LIMIT_CAPACITY"
RATE_LIMIT_REFILL_ENV = "GFLOW_MCP_RATE_LIMIT_REFILL_SECONDS"

DEFAULT_BUCKET_CAPACITY = 8
DEFAULT_REFILL_SECONDS = 20.0


def _parse_int_env(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def _parse_float_env(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val > 0 else default
    except ValueError:
        return default


class GenerationRateLimiter:
    """Async token-bucket limiter for reCAPTCHA-guarded MCP generation tools."""

    def __init__(
        self,
        *,
        capacity: int = DEFAULT_BUCKET_CAPACITY,
        refill_seconds: float = DEFAULT_REFILL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._capacity = max(0, int(capacity))
        self._refill_seconds = max(0.01, float(refill_seconds))
        self._clock = clock
        self._tokens = float(self._capacity)
        self._last_refill = self._clock()
        self._lock = asyncio.Lock()

    @classmethod
    def from_env(cls) -> "GenerationRateLimiter":
        return cls(
            capacity=_parse_int_env(RATE_LIMIT_CAPACITY_ENV, DEFAULT_BUCKET_CAPACITY),
            refill_seconds=_parse_float_env(RATE_LIMIT_REFILL_ENV, DEFAULT_REFILL_SECONDS),
        )

    @property
    def enabled(self) -> bool:
        return self._capacity > 0

    def reset(self) -> None:
        self._tokens = float(self._capacity)
        self._last_refill = self._clock()

    def refund(self) -> None:
        """Return one token, e.g. when a request was rejected locally before reaching Google Flow."""
        if not self.enabled:
            return
        self._tokens = min(float(self._capacity), self._tokens + 1.0)

    @asynccontextmanager
    async def guard(self, tool_name: str) -> AsyncIterator[None]:
        """Consume a token; refund it if the call fails with a local ``fix_input`` error (charged='no')."""
        await self.acquire(tool_name)
        try:
            yield
        except GFlowError as exc:
            if getattr(exc, "next_action", None) == "fix_input" and getattr(exc, "charged", None) == "no":
                self.refund()
            raise

    async def acquire(self, tool_name: str) -> None:
        """Consume one token or raise :class:`RateLimitedError` (`charged='no'`, `next_action='retry_after'`)."""
        if not self.enabled:
            return
        async with self._lock:
            now = self._clock()
            elapsed = max(0.0, now - self._last_refill)
            self._tokens = min(
                float(self._capacity),
                self._tokens + elapsed / self._refill_seconds,
            )
            self._last_refill = now
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return
            needed = 1.0 - self._tokens
            retry_after = max(1, int(math.ceil(needed * self._refill_seconds)))
            raise RateLimitedError(
                f"Local MCP generation rate limit reached on {tool_name} "
                f"(capacity={self._capacity}, 1 token/{self._refill_seconds:g}s) to avoid triggering "
                f"Google Flow WAF bursts. Wait ~{retry_after}s before retrying.",
                details={
                    "tool": tool_name,
                    "source": "local_mcp_rate_limiter",
                    "retry_after_seconds": retry_after,
                    "capacity": self._capacity,
                    "refill_seconds": self._refill_seconds,
                },
            )
