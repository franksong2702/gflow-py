"""One event-loop-local scheduler per MCP server and its active profile."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

from ..client import FlowClient
from ..exceptions import (
    GFlowError, ProfileLockedError, QuotaExceededError, RateLimitedError,
    RiskChallengedError, ValidationError,
)
from ..types import MediaItem
from ._jobs import STALE_RUNNING_JOB_SECONDS
from ._ratelimit import GenerationRateLimiter, _parse_int_env


class GenerationScheduler:
    def __init__(self, limiter: GenerationRateLimiter, *, clock: Callable[[], float] = time.monotonic):
        self._limiter = limiter
        self._clock = clock
        self._limit = _parse_int_env("GFLOW_MCP_MAX_PENDING_OUTPUTS", 4) or 4
        self._reserved = 0
        self._pending: dict[str, tuple[str, float]] = {}
        self._reads: dict[tuple[str, ...], asyncio.Task[list[MediaItem]]] = {}
        self._until = 0.0
        self._stop: type[RiskChallengedError] | type[QuotaExceededError] | None = None

    def status(self) -> dict[str, Any]:
        now = self._clock()
        for mid, (_, seen) in list(self._pending.items()):
            if now - seen >= STALE_RUNNING_JOB_SECONDS:
                del self._pending[mid]
        return {
            "source": "local_mcp_scheduler",
            "max_outputs": self._limit,
            "reserved_outputs": self._reserved,
            "pending_outputs": len(self._pending),
            "pending_job_ids": sorted({job for job, _ in self._pending.values()}),
            "paused_reason": self._stop.error_code if self._stop else None,
            "retry_after_seconds": max(0, math.ceil(self._until - now)),
        }

    def _check(self, count: int = 0) -> None:
        state = self.status()
        if self._stop and (count or self._stop is RiskChallengedError):
            raise self._stop("Paused until operator resolves the account issue and restarts MCP.", details=state)
        if state["retry_after_seconds"]:
            raise RateLimitedError("Respect the upstream cooldown before polling or submitting.", details=state)
        if count > self._limit:
            raise ValidationError(f"Request at most {self._limit} outputs per call.", details=state)
        if count and count + self._reserved + len(self._pending) > self._limit:
            raise RateLimitedError(
                "Output capacity in use. Check pending jobs with flow_poll_media before submitting.",
                details={**state, "requested_outputs": count, "retry_after_seconds": 5},
            )

    def _observe(self, exc: GFlowError) -> None:
        if isinstance(exc, RiskChallengedError):
            self._stop = RiskChallengedError
        elif isinstance(exc, QuotaExceededError) and not self._stop:
            self._stop = QuotaExceededError
        elif isinstance(exc, RateLimitedError) and not isinstance(exc, ProfileLockedError):
            delay = exc.details.get("retry_after_seconds")
            if not isinstance(delay, int) or delay <= 0:
                delay = 30
                exc.details["retry_after_seconds"] = delay
            self._until = max(self._until, self._clock() + max(1, delay))

    @asynccontextmanager
    async def guard(self, tool: str, count: int = 1) -> AsyncIterator[None]:
        # No await between admission and reservation. The bucket is separate:
        # a local token shortage must never trigger an upstream cooldown.
        if count < 1:
            raise ValidationError("count must be positive.")
        self._check(count)
        self._reserved += count
        try:
            async with self._limiter.guard(tool):
                try:
                    yield
                except GFlowError as exc:
                    self._observe(exc)
                    raise
        finally:
            self._reserved -= count

    def track(self, job_id: str, ids: list[str]) -> None:
        for mid in ids:
            self._pending[mid] = (job_id, self._clock())

    async def poll(self, client: FlowClient, ids: list[str]) -> list[MediaItem]:
        key = tuple(ids)
        if key not in self._reads:
            task = asyncio.create_task(self._read(client, key))
            self._reads[key] = task
            # Observe exceptions even if every caller disconnects.
            task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        return await asyncio.shield(self._reads[key])

    async def _read(self, client: FlowClient, key: tuple[str, ...]) -> list[MediaItem]:
        try:
            self._check()
            try:
                items = await client.poll_media(list(key), wait=False)
            except GFlowError as exc:
                self._observe(exc)
                for mid in exc.details.get("settled_media_ids", []):
                    self._pending.pop(mid, None)
                raise
            for item in items:
                if item.download_url or item.status == "failed":
                    self._pending.pop(item.id, None)
                elif item.id in self._pending:
                    self.track(self._pending[item.id][0], [item.id])
            return items
        finally:
            self._reads.pop(key, None)
