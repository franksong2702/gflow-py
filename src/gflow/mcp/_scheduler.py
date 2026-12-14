"""One event-loop-local scheduler per MCP server and its active profile."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

from .._stats import event
from .._mcp_pause import PauseStore, check_pause, pause_state, persist_risk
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
        clock: Callable[[], float] = time.monotonic, profile: str | None = None,
    ) -> None:
        self._limiter = limiter
        self._clock = clock
        self._limit = _parse_int_env("GFLOW_MCP_MAX_PENDING_OUTPUTS", 1) or 1
        self._jobs = jobs
        self._ttl = _parse_int_env("GFLOW_MCP_PENDING_TTL_SECONDS", 1800) or 1800
        self._uncertain: dict[str, tuple[int, float]] = {}
        self._raw_delay: int | None = None
        self._reserved = 0
        self._pending: dict[str, tuple[str, float]] = {}
        self._reads: dict[tuple[str, ...], asyncio.Task[list[MediaItem]]] = {}
        self._until = 0.0
        self._profile = profile
        self._pauses = PauseStore(profile) if profile else None
        self._memory_stop: str | None = None
        if jobs and profile:
            for jid, status, age in jobs.outstanding_exports(profile):
                if age < self._ttl:
                    if status == "uncertain":
                        self._uncertain[jid] = (1, clock() - age)
                    else:
                        self._pending["export:" + jid] = (jid, clock() - age)

    def _pause(self, reason: str, exc: GFlowError) -> None:
        event(self._profile, "paused_" + reason)
        if self._pauses:
            try:
                self._pauses.record(reason)
                return
            except OSError:
                # Keep the upstream signal and fail closed in this process.
                exc.details["pause_storage_error"] = True
        if self._memory_stop != "risk":
            self._memory_stop = reason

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
        reason, storage_error = pause_state(self._pauses, self._memory_stop)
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
            "paused_reason": reason,
            "automatic_resume": False,
            "provider_status": "unknown",
            "pause_storage_error": storage_error,
            **self._cooldown(),
        }

    def _check(self, count: int = 0) -> None:
        state = self.status()
        check_pause(state["paused_reason"], render=bool(count), details=state, profile=self._profile)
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
            if self._profile:
                persist_risk(self._profile, exc)
            if not self._profile or exc.details.get("pause_storage_error"):
                self._memory_stop = "risk"
        elif isinstance(exc, QuotaExceededError):
            self._pause("quota", exc)
        elif isinstance(exc, RateLimitedError) and not isinstance(exc, ProfileLockedError):
            event(self._profile, "cooldown")
            delay = exc.details.get("retry_after_seconds")
            raw = delay if isinstance(delay, int) and delay > 0 else None
            delay = raw if raw and raw <= MAX_RETRY_AFTER_SECONDS else DEFAULT_COOLDOWN_SECONDS
            until = self._clock() + delay
            if until > self._until:
                self._until = until
                self._raw_delay = raw
            exc.details.update(self._cooldown())

    @contextmanager
    def session(self) -> Iterator[None]:
        """Guard bootstrap and reads without reserving capacity or blocking on render quota."""
        reason, _ = pause_state(self._pauses, self._memory_stop)
        check_pause(reason, render=False, details={}, profile=self._profile)
        try:
            yield
        except RiskChallengedError as exc:
            self._observe(exc)
            raise

    def check_mutation(self) -> None:
        self._check()

    @contextmanager
    def mutation(self, *, render_count: int = 0) -> Iterator[None]:
        """Gate writes without consuming render capacity, including signed uploads."""
        self._check(render_count)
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

    def release_resolved(self, job_id: str) -> None:
        """Release only this job's slots. Its old idempotency claim stays intact."""
        self._uncertain.pop(job_id, None)
        for mid, (owner, _) in list(self._pending.items()):
            if owner == job_id:
                self._pending.pop(mid)

    def track(self, job_id: str, ids: list[str]) -> None:
        self._uncertain.pop(job_id, None)
        for mid in ids:
            self._pending[mid] = (job_id, self._clock())

    async def poll(self, client: FlowClient, ids: list[str]) -> list[MediaItem]:
        requested = [mid.strip() for mid in ids if mid.strip()]
        key = tuple(sorted(set(requested)))
        if key not in self._reads:
            task = asyncio.create_task(self._read(client, key))
            self._reads[key] = task
            # Observe exceptions even if every caller disconnects.
            task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        items = await asyncio.shield(self._reads[key])
        by_id = {item.id: item for item in items}
        return [by_id[mid] for mid in requested if mid in by_id]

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
