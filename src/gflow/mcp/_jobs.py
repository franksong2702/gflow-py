"""Persistent job registry & idempotency coordinator (`P1-4`).

Run one writer per jobs file. Each store coalesces concurrent submissions
by (operation, key) and replays retained jobs with matching parameters.
The shielded task persists a record after submit_fn returns. A crash before
persistence or a stale write from another store can leave a job untracked.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from ..exceptions import ERR_UPSTREAM_ERROR, GFlowError, NotFoundError, ValidationError
from ..paths import _atomic_write_json, get_home_dir

JOB_RETENTION_SECONDS = 7 * 86400  # 7 days
STALE_RUNNING_JOB_SECONDS = 2 * 3600  # 2 hours max wall-clock before an unpolled running job is marked timed_out
MAX_STORED_JOBS = 2000

_IdemKey = tuple[str, str]  # (operation, trimmed idempotency key)

# Status of a record whose submission may have been accepted upstream although the call
# failed (lost response, timeout after submit, ...). Its idempotency key stays claimed, so
# a retry with the same key cannot pay for the same work twice.
UNCERTAIN_STATUS = "uncertain"


def _outcome_unknown(exc: GFlowError) -> bool:
    """True when the error says the work may have been accepted and must be reconciled."""
    return exc.charged == "yes" or exc.next_action == "reconcile"


class JobStore:
    """File-backed (`0600`) job & idempotency registry with single-flight coalescing."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or (get_home_dir() / "jobs.json")
        self._lock = asyncio.Lock()
        self._in_flight: dict[_IdemKey, asyncio.Task[dict[str, Any]]] = {}
        self._in_flight_fp: dict[_IdemKey, str | None] = {}
        self._jobs: dict[str, dict[str, Any]] = {}
        self._idem_index: dict[_IdemKey, str] = {}
        self._load()

    def reload_before_serving(self) -> None:
        """Refresh an embedded server's snapshot under its lifetime lease."""
        self._jobs.clear()
        self._idem_index.clear()
        self._load()

    def _idem_composite(self, op: str, key: str) -> _IdemKey:
        return op, key.strip()

    @staticmethod
    def _expire_stale_running_record(rec: dict[str, Any], now: float) -> bool:
        """Transition abandoned ``status == 'running'`` jobs past ``STALE_RUNNING_JOB_SECONDS`` to ``timed_out``."""
        if rec.get("status") != "running":
            return False
        last_touch = float(rec.get("updated_at_epoch") or rec.get("created_at_epoch") or now)
        if now - last_touch > STALE_RUNNING_JOB_SECONDS:
            rec["status"] = "timed_out"
            rec["updated_at_epoch"] = int(now)
            return True
        return False

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            jobs = raw.get("jobs", {})
            mutated = False
            if isinstance(jobs, dict):
                now = time.time()
                for jid, rec in jobs.items():
                    if isinstance(rec, dict) and now - float(rec.get("created_at_epoch", now)) <= JOB_RETENTION_SECONDS:
                        row = dict(rec)
                        if self._expire_stale_running_record(row, now):
                            mutated = True
                        self._jobs[str(jid)] = row
                        ik = row.get("idempotency_key")
                        op = row.get("op")
                        if isinstance(ik, str) and ik and isinstance(op, str) and op:
                            self._idem_index[self._idem_composite(op, ik)] = str(jid)
            if mutated:
                self._prune_and_persist_unlocked()
        except (OSError, ValueError):
            pass

    def _prune_and_persist_unlocked(self) -> None:
        now = time.time()
        for rec in self._jobs.values():
            self._expire_stale_running_record(rec, now)

        expired = [
            jid
            for jid, rec in self._jobs.items()
            if now - float(rec.get("created_at_epoch", now)) > JOB_RETENTION_SECONDS
        ]
        for jid in expired:
            rec = self._jobs.pop(jid, None)
            if rec and rec.get("idempotency_key") and rec.get("op"):
                self._idem_index.pop(self._idem_composite(rec["op"], rec["idempotency_key"]), None)

        while len(self._jobs) > MAX_STORED_JOBS:
            oldest = min(self._jobs, key=lambda k: float(self._jobs[k].get("created_at_epoch", 0)))
            rec = self._jobs.pop(oldest, None)
            if rec and rec.get("idempotency_key") and rec.get("op"):
                self._idem_index.pop(self._idem_composite(rec["op"], rec["idempotency_key"]), None)

        _atomic_write_json(self._path, {"jobs": self._jobs}, mode=0o600)

    @staticmethod
    def _check_fingerprint(
        *,
        op: str,
        key: str | None,
        stored: Any,
        incoming: str | None,
        job_id: str | None,
    ) -> None:
        """Reject reuse of ``key`` when both fingerprints are known and differ.

        Legacy records without a stored fingerprint, or callers that pass none, keep plain reuse semantics.
        """
        if isinstance(stored, str) and stored and incoming and stored != incoming:
            where = f"job {job_id!r}" if job_id else "an in-flight submission"
            raise ValidationError(
                f"idempotency_key {key!r} was already used for {op!r} with different parameters ({where}); "
                "use a new idempotency_key when changing prompt/model/aspect_ratio/etc. "
                "(idempotency_key 已用于不同参数，请换新 key)"
            )

    def is_submitting(self, op: str, key: str) -> bool:
        """A shielded submission can outlive the caller that started it."""
        return self._idem_composite(op, key) in self._in_flight

    def outstanding_exports(self, profile: str) -> list[tuple[str, str, float]]:
        """Pending render capacity survives server restarts, subject to the original TTL."""
        now = time.time()
        return [
            (jid, row["status"], max(0.0, now - row["created_at_epoch"]))
            for jid, row in self._jobs.items()
            if row.get("step_export") and row.get("profile") == profile
            and row.get("status") in ("running", UNCERTAIN_STATUS)
        ]

    def by_operation(self, op: str, key: str) -> dict[str, Any] | None:
        """Resolve an exact operation/key pair, even when other operations share the key."""
        jid = self._idem_index.get(self._idem_composite(op, key))
        return self.lookup(job_id=jid) if jid else None

    async def claim_export(self, jid: str, key: str, fingerprint: str, metadata: dict[str, Any]) -> None:
        """Inside submit_or_reuse, durably claim the key just before the render RPC."""
        async with self._lock:
            comp = self._idem_composite("scene_export", key)
            if self._in_flight.get(comp) is not asyncio.current_task() or comp in self._idem_index:
                raise ValidationError("Export key is not owned by this submission.")
            self._jobs[jid] = {
                **metadata, "op": "scene_export", "job_id": jid, "idempotency_key": key,
                "params_fingerprint": fingerprint, "created_at_epoch": int(time.time()),
                "status": UNCERTAIN_STATUS, "next_action": "reconcile",
            }
            self._idem_index[comp] = jid
            self._prune_and_persist_unlocked()
            if jid not in self._jobs:
                raise ValidationError("Cannot retain export claim. Check job storage.")

    async def submit_or_reuse(
        self,
        *,
        op: str,
        idempotency_key: str | None,
        submit_fn: Callable[[str], Awaitable[dict[str, Any]]],
        params_fingerprint: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Execute ``submit_fn(job_id)`` once, or return existing record if ``idempotency_key`` matches.

        When ``params_fingerprint`` is given and the same ``(op, idempotency_key)`` was previously used
        (committed or in-flight) with a different fingerprint, raises :class:`ValidationError`
        (``INVALID_INPUT``) instead of replaying the old job.

        Returns ``(job_record, is_idempotent_replay)``.
        """
        cleaned_key = (idempotency_key or "").strip() or None
        comp_key = self._idem_composite(op, cleaned_key) if cleaned_key else None
        fingerprint = (params_fingerprint or "").strip() or None

        existing_task: asyncio.Task[dict[str, Any]] | None = None
        async with self._lock:
            if comp_key is not None:
                if comp_key in self._idem_index:
                    jid = self._idem_index[comp_key]
                    if jid in self._jobs:
                        self._check_fingerprint(
                            op=op,
                            key=cleaned_key,
                            stored=self._jobs[jid].get("params_fingerprint"),
                            incoming=fingerprint,
                            job_id=jid,
                        )
                        self._raise_if_uncertain(self._jobs[jid])
                        return dict(self._jobs[jid]), True
                existing_task = self._in_flight.get(comp_key)
                if existing_task is not None:
                    self._check_fingerprint(
                        op=op,
                        key=cleaned_key,
                        stored=self._in_flight_fp.get(comp_key),
                        incoming=fingerprint,
                        job_id=None,
                    )

            if existing_task is None:
                job_id = f"job_{uuid.uuid4().hex[:16]}"

                async def _runner() -> dict[str, Any]:
                    try:
                        try:
                            created_meta = await submit_fn(job_id)
                        except GFlowError as exc:
                            if _outcome_unknown(exc) and job_id not in self._jobs:
                                exc.details["job_id"] = job_id
                                await self._record_uncertain(job_id, op, cleaned_key, fingerprint, comp_key, exc)
                            raise
                        record: dict[str, Any] = {
                            "job_id": job_id,
                            "op": op,
                            "idempotency_key": cleaned_key,
                            "params_fingerprint": fingerprint,
                            "created_at_epoch": int(time.time()),
                            **created_meta,
                        }
                        async with self._lock:
                            self._jobs[job_id] = record
                            if comp_key is not None:
                                self._idem_index[comp_key] = job_id
                            self._prune_and_persist_unlocked()
                        return record
                    finally:
                        if comp_key is not None:
                            async with self._lock:
                                self._in_flight.pop(comp_key, None)
                                self._in_flight_fp.pop(comp_key, None)

                task = asyncio.create_task(_runner())
                if comp_key is not None:
                    self._in_flight[comp_key] = task
                    self._in_flight_fp[comp_key] = fingerprint
            else:
                task = None

        if existing_task is not None:
            rec = await asyncio.shield(existing_task)
            return dict(rec), True

        assert task is not None
        rec = await asyncio.shield(task)
        return dict(rec), False

    async def _record_uncertain(
        self,
        job_id: str,
        op: str,
        key: str | None,
        fingerprint: str | None,
        comp_key: _IdemKey | None,
        exc: GFlowError,
    ) -> None:
        """Keep an unconfirmed submission queryable by job ID and any supplied key."""
        record: dict[str, Any] = {
            "job_id": job_id,
            "op": op,
            "idempotency_key": key,
            "params_fingerprint": fingerprint,
            "created_at_epoch": int(time.time()),
            "status": UNCERTAIN_STATUS,
            "next_action": "reconcile",
            "error": exc.to_error_payload().get("error", {"message": str(exc)}),
        }
        async with self._lock:
            self._jobs[job_id] = record
            if comp_key is not None:
                self._idem_index[comp_key] = job_id
            self._prune_and_persist_unlocked()

    @staticmethod
    def _raise_if_uncertain(record: dict[str, Any]) -> None:
        """Refuse to replay a key whose earlier submission may already have been accepted."""
        if record.get("status") != UNCERTAIN_STATUS:
            return
        raise GFlowError(
            f"An earlier {record.get('op')!r} submission with idempotency_key "
            f"{record.get('idempotency_key')!r} has an unknown outcome and may have been charged. "
            "Check the project's media (flow_project_contents) before submitting again; "
            "to resubmit, use a new idempotency_key.",
            error_code=ERR_UPSTREAM_ERROR,
            retriable=False,
            charged="maybe",
            next_action="reconcile",
            details={"job_id": record.get("job_id"), "previous_error": record.get("error")},
        )

    async def update_job(self, job_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        async with self._lock:
            if job_id not in self._jobs:
                return None
            self._jobs[job_id] = {
                **self._jobs[job_id],
                **updates,
                "updated_at_epoch": int(time.time()),
            }
            self._prune_and_persist_unlocked()
            return dict(self._jobs[job_id]) if job_id in self._jobs else None

    def lookup(
        self,
        *,
        job_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        if job_id:
            jid = job_id.strip()
            if jid in self._jobs:
                return dict(self._jobs[jid])
            raise NotFoundError(f"Job {jid!r} not found.")

        if idempotency_key:
            ik = idempotency_key.strip()
            matches = [
                jid for (_, key), jid in self._idem_index.items()
                if key == ik and jid in self._jobs
            ]
            if len(matches) > 1:
                raise ValidationError(
                    "This idempotency_key matches multiple operations. Poll with the specific job_id."
                )
            if matches:
                return dict(self._jobs[matches[0]])
            raise NotFoundError(f"No job found for idempotency_key {ik!r}.")

        raise NotFoundError("Neither job_id nor idempotency_key matched any stored job.")
