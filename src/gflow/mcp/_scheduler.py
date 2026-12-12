"""One event-loop-local scheduler per MCP server and its active profile."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

from ..client import FlowClient
from ..exceptions import (
    GFlowError, NotFoundError, ProfileLockedError, QuotaExceededError, RateLimitedError,
    RiskChallengedError, ValidationError,
)
from ..types import MediaItem
from ._jobs import JobStore, _outcome_unknown
from ._ratelimit import GenerationRateLimiter, _parse_int_env


MAX_RETRY_AFTER_SECONDS = 24 * 3600
DEFAULT_COOLDOWN_SECONDS = 30


class GenerationScheduler:
    def __init__(
        self, limiter: GenerationRateLimiter, *, jobs: JobStore | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._limiter = limiter
        self._clock = clock
        self._limit = _parse_int_env("GFLOW_MCP_MAX_PENDING_OUTPUTS", 4) or 4
        self._jobs = jobs
        self._ttl = _parse_int_env("GFLOW_MCP_PENDING_TTL_SECONDS", 1800) or 1800
        self._uncertain: dict[str, tuple[int, float]] = {}
        self._raw_delay: int | None = None
        self._reserved = 0
        self._pending: dict[str, tuple[str, float]] = {}
        self._reads: dict[tuple[str, ...], asyncio.Task[list[MediaItem]]] = {}
        self._until = 0.0
        self._stop: type[RiskChallengedError] | type[QuotaExceededError] | None = None

    def _resolved(self, job: str) -> bool:
        if self._jobs is None:
            return False
        try:
            return self._jobs.lookup(job_id=job).get("status") in {"completed", "failed"}
        except NotFoundError:
            return False

    def _cooldown(self) -> dict[str, int | None]:
        remaining = max(0, math.ceil(self._until - self._clock()))
        return {
            "retry_after_seconds": min(900, remaining),
            "cooldown_remaining_seconds": remaining,
            "upstream_retry_after_seconds": self._raw_delay if remaining else None,
        }

    def status(self) -> dict[str, Any]:
        now = self._clock()
        for mid, (_, seen) in list(self._pending.items()):
            if now - seen >= self._ttl:
                del self._pending[mid]
        for job, (_, seen) in list(self._uncertain.items()):
            if now - seen >= self._ttl or self._resolved(job):
                del self._uncertain[job]
        held = sum(count for count, _ in self._uncertain.values())
        return {
            "pending_ttl_seconds": self._ttl,
            "uncertain_job_ids": sorted(self._uncertain),
            "uncertain_outputs": held,
            "source": "local_mcp_scheduler",
            "max_outputs": self._limit,
            "reserved_outputs": self._reserved,
            "pending_outputs": len(self._pending) + held,
            "pending_job_ids": sorted({job for job, _ in self._pending.values()}),
            "paused_reason": self._stop.error_code if self._stop else None,
            **self._cooldown(),
        }

    def _check(self, count: int = 0) -> None:
        state = self.status()
        if self._stop and (count or self._stop is RiskChallengedError):
            raise self._stop("Paused until operator resolves the account issue and restarts MCP.", details=state)
        if state["retry_after_seconds"]:
            raise RateLimitedError("Respect the upstream cooldown before polling or submitting.", details=state)
        if count > self._limit:
            raise ValidationError(f"Request at most {self._limit} outputs per call.", details=state)
        if count and count + self._reserved + state["pending_outputs"] > self._limit:
            raise RateLimitedError(
                "Capacity in use. Poll pending jobs, and reconcile uncertain jobs before submitting.",
                details={**state, "requested_outputs": count, "retry_after_seconds": 5},
            )

    def _observe(self, exc: GFlowError) -> None:
        if isinstance(exc, RiskChallengedError):
            self._stop = RiskChallengedError
        elif isinstance(exc, QuotaExceededError) and not self._stop:
            self._stop = QuotaExceededError
        elif isinstance(exc, RateLimitedError) and not isinstance(exc, ProfileLockedError):
            delay = exc.details.get("retry_after_seconds")
            raw = delay if isinstance(delay, int) and delay > 0 else None
            delay = raw if raw and raw <= MAX_RETRY_AFTER_SECONDS else DEFAULT_COOLDOWN_SECONDS
            until = self._clock() + delay
            if until > self._until:
                self._until = until
                self._raw_delay = raw
            exc.details.update(self._cooldown())

    def check_mutation(self) -> None:
        self._check()

    @contextmanager
    def mutation(self) -> Iterator[None]:
        """Gate writes without consuming render capacity, including signed uploads."""
        self._check()
        try:
            yield
        except GFlowError as exc:
            self._observe(exc)
            raise

    @asynccontextmanager
    async def guard(self, tool: str, count: int = 1, *, job_id: str | None = None) -> AsyncIterator[None]:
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
                    if job_id and _outcome_unknown(exc):
                        self._uncertain[job_id] = (count, self._clock())
                    raise
        finally:
            self._reserved -= count

    def track(self, job_id: str, ids: list[str]) -> None:
        self._uncertain.pop(job_id, None)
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
