"""One durable batch state machine, independent of the transport and session owner."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from typing import Any

from . import _model_policy as defaults
from ._batch import BatchStore, Row, digest, plan_steps, revise
from ._batch_budget import check_pending_edits, configure, release_unsubmitted, reserve
from ._web_batch import WebDriver, advance_web, check_new_batch
from ._batch_resolution import settled_outcome, verify_media, verify_membership
from ._client.media import RemoteMediaId
from .client import FlowClient
from .exceptions import GFlowError, NotFoundError, ValidationError
from .preflight import _ref_token, _video_duration
from .types import MediaItem


class Driver:
    """Adapters own session lifetime, transport errors and local job lookup."""
    source = "cli"

    async def client(self) -> FlowClient:
        raise NotImplementedError

    def guard(self, count: int = 0) -> AbstractContextManager[Any]:
        return nullcontext()

    def lookup(self, key: str) -> Row | None:
        return None

    def check_orphan(self, row: Row) -> None:
        if row.get("transport") != "cli":
            raise ValidationError("Use MCP to check its job store before resolving this submission.")

    async def sync(self, record: Row) -> None:
        """Consume cross-transport settlements only in the job store owner."""

    def release(self, job_id: str) -> None:
        pass

    def error(self, exc: Exception) -> Row:
        return exc.to_error_payload()["error"] if isinstance(exc, GFlowError) else {}

    async def submit(self, row: Row, args: Row) -> Row:
        raise NotImplementedError

    async def poll(self, row: Row) -> Row:
        raise NotImplementedError

    async def read(self, mid: str) -> MediaItem:
        with self.guard():
            return await (await self.client()).get_media(mid)

    async def contents(self, project: str):
        with self.guard():
            return await (await self.client()).get_project_contents(project)

    async def verify(self, project: str, kind: str, ids: list[str]) -> None:
        await verify_media(project, kind, ids, self.read, self.contents)


def _arguments(step: Row, previous: list[Row]) -> Row:
    ids = {r["step_id"]: r["media_ids"][0] for r in previous}
    if previous:
        ids["prev"] = previous[-1]["media_ids"][0]

    def resolve(value: str) -> str:
        return RemoteMediaId(ids[_ref_token(value)] if value.startswith("$") else value)

    args = {k: step[k] for k in ("prompt", "model", "aspect_ratio", "resolution") if k in step}
    if "video_media_id" in step:
        args["video_media_id"] = resolve(step["video_media_id"])
    if step["op"] == "frame_save":
        return dict(args, timestamp_seconds=step.get("at", 0))
    for key in ("start_time_seconds", "end_time_seconds"):
        if key in step:
            args[key] = step[key]
    if step["op"] in {"generate_video", "extend_video"}:
        args.setdefault("model", defaults.VIDEO)
        args["duration_seconds"] = _video_duration(step)
    for field in ("base_image", "start_frame", "end_frame"):
        if field in step:
            args[field + "_media_id"] = resolve(step[field])
    args["reference_media_ids"] = [resolve(v) for v in step.get("refs", [])]
    return args


def _capture(row: Row, result: Row) -> None:
    ids = result.get("media_ids") or []
    status = result.get("status", "running")
    if not all(ids) or len(set(ids)) != len(ids) or len(ids) != row["count"]:
        status = "uncertain"
    if not ids or status not in {"completed", "running", "failed"}:
        status = "uncertain"
    row.update(status=status, job_id=result.get("job_id"), media_ids=[mid for mid in ids if mid])
    if status in {"failed", "uncertain"} and row["media_ids"]:
        items = result.get("items") or []
        _record_outcomes(row, {
            "failed_media_ids": [i["media_id"] for i in items if i.get("status") == "failed"],
            "completed_media_ids": [i["media_id"] for i in items if i.get("download_url")],
        })


async def _frame(driver: Driver, save: Callable[[], None], row: Row, args: Row) -> None:
    # Frame saving is a synchronous mutation without a JobStore handle. A lost
    # response must remain blocked even if a subsequent detail read failed.
    with driver.guard():
        client = await driver.client()
        row["status"] = "uncertain"
        save()
        item = await client.save_video_frame(
            args["project_id"], args["video_media_id"], timestamp_seconds=args["timestamp_seconds"],
            fetch_details=False,
        )
        row["media_ids"] = [item.id] if item.id else []
        if item.id:
            row["status"] = "running"
            if item.project_id == args["project_id"] and item.media_type == "image" and item.download_url:
                row["status"] = "completed"
        save()


async def _frame_status(driver: Driver, project: str, mid: str) -> str:
    """Read an existing frame only. Never repeat the save to refresh a link."""
    try:
        with driver.guard():
            item = await (await driver.client()).get_media(mid)
        if item.id != mid or (item.project_id and item.project_id != project):
            return "uncertain"
        if item.status == "failed":
            return "uncertain"
        if item.status in ("running", "pending"):
            return "running"
        if item.media_type != "image":
            return "uncertain"
        if not item.download_url:
            return "running"
        if not item.project_id:
            verify_membership(await driver.contents(project), project, {mid})
    except (NotFoundError, ValidationError):
        return "uncertain"
    return "completed"


async def _dispatch(driver: Driver, save: Callable[[], None], record: Row, row: Row, args: Row) -> None:
    row.update(status="submitting", transport=driver.source)
    save()  # Reservation and intent are durable before an external mutation.
    try:
        result = await driver.submit(row, args)
    except Exception as exc:
        error = driver.error(exc)
        job = driver.lookup(row["idempotency_key"])
        if job:
            _capture(row, job)
            _capture_failure(row, error)
        elif error.get("details", {}).get("settled_media_ids"):
            row["media_ids"] = error["details"]["settled_media_ids"]
            _record_outcomes(row, error["details"])
        elif error.get("charged") == "no" and error.get("next_action") != "reconcile":
            row["status"] = "pending"
            release_unsubmitted(record)
        else:
            row["status"] = "uncertain"
        save()
        raise
    _capture(row, result)
    save()


async def _recover(driver: Driver, save: Callable[[], None], row: Row, project: str) -> None:
    if row["op"] == "frame_save":
        row["status"] = await _frame_status(driver, project, row["media_ids"][0])
        if row["status"] == "running":
            row["frame_checks"] = row.get("frame_checks", 0) + 1
            if row["frame_checks"] >= 3:
                row["status"] = "uncertain"  # Preserve the ID for explicit reconciliation.
        save()
        return
    if row["status"] == "submitting":
        job = driver.lookup(row["idempotency_key"])
        if not job:
            raise GFlowError("No durable job yet. Check the existing submission before continuing.",
                             retriable=False, next_action="reconcile")
        _capture(row, job)
        save()
    if row["status"] == "running":
        try:
            result = await driver.poll(row)
        except Exception as exc:
            _capture_failure(row, driver.error(exc))
            save()
            raise
        _capture(row, result)
        save()


def _capture_failure(row: Row, error: Row) -> None:
    # The SDK raises on failed media instead of returning a failed row.
    details = error.get("details", {})
    if set(details.get("settled_media_ids", [])).intersection(row["media_ids"]):
        _record_outcomes(row, details)


def _record_outcomes(row: Row, details: Row) -> None:
    """A settled output can be a success. Only proven total failure allows retry."""
    ids = row["media_ids"]
    failed = [m for m in ids if m in details.get("failed_media_ids", [])]
    completed = [m for m in ids if m in details.get("completed_media_ids", [])]
    row.update(
        failed_media_ids=failed, completed_media_ids=completed,
        status=settled_outcome(ids, row["count"], failed, completed),
    )


async def advance_row(driver: Driver, save: Callable[[], None], record: Row, row: Row,
                      project: str, steps: list[Row], index: int, args: Row, identity: str) -> None:
    """Perform one action. Never submit as a consequence of polling or recovery."""
    if row["status"] in {"submitting", "running"}:
        await _recover(driver, save, row, project)
        return
    if row["status"] != "pending" or record.get("cancelled"):
        return
    if row["op"] == "frame_save":
        await _frame(driver, save, row, args)
        return
    row["idempotency_key"] = "batch_" + digest(
        [identity, record["revision"], row["fingerprint"], row.get("attempt", 0)]
    )
    if "budget" in record or "expected_quote" in steps[index]:
        args["max_credits"] = await reserve(driver, record, row, steps, index)
    await _dispatch(driver, save, record, row, args)


def _checkpoint(store: BatchStore, record: Row, row: Row) -> None:
    store.note_settlement(record, row)
    store.save(record)


async def _advance(driver: Driver, store: BatchStore, project: str, record: Row, steps: list[Row]) -> Row:
    rows = record["steps"]
    for i, row in enumerate(rows):
        if row["status"] == "completed":
            continue
        args: Row = {}
        if row["status"] == "pending":
            args = _arguments(steps[i], rows[:i])
            args["project_id"] = project
            if "video_media_id" in args:
                await driver.verify(project, "video", [args["video_media_id"]])
        await advance_row(driver, lambda: _checkpoint(store, record, row), record, row, project, steps, i, args, store.identity)
        break
    return store.status()


async def run(driver: Driver | WebDriver, store: BatchStore, project: str, steps: list[Row],
               resume: bool, revision: int | None, cap: int | None) -> Row:
    old = store.load()
    if resume and old is None:
        raise NotFoundError("Cannot resume a missing batch. Check project_id and batch_key.")
    if isinstance(driver, WebDriver):
        return await advance_web(driver, store, project, steps, old, resume, revision, cap)
    if old is None:
        check_new_batch(store)
    if old and old.get("executor"):
        raise ValidationError("Cannot switch execution paths for a saved batch.")
    if old and resume:
        await driver.sync(old)
    if old and old.get("cancelled"):
        # Never pass cancelled plans through revision, budgeting or dispatch.
        active = next((r for r in old["steps"] if r["status"] != "completed"), None)
        if resume and active and active["status"] in {"submitting", "running"}:
            await _recover(driver, lambda: _checkpoint(store, old, active), active, project)
        return store.status()
    record = revise(plan_steps(steps, old), old, revision)
    configure(record, cap, new=old is None)
    if old and not resume:
        return store.status()
    check_pending_edits(record)
    if record is not old:
        store.save(record, start=old is None)
    return await _advance(driver, store, project, record, steps)
