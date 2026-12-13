"""Caller-driven batches. One advance does at most one submission or one poll."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Literal

from fastmcp.exceptions import ToolError

from .. import _model_policy as defaults
from .._client.media import RemoteMediaId
from ..exceptions import GFlowError, NotFoundError, ValidationError
from ..preflight import _ref_token, _video_duration
from ._batch import BatchStore, Row, digest, plan_steps, revise
from ._batch_budget import configure, release_unsubmitted, reserve
from ._batch_resolve import _verify_membership, resolve, verify_ready
from ._errors import structured_tool
from ._toolctx import ToolContext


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
        args.setdefault("model", defaults.VIDEO)  # Match preflight, including the 8 s default.
        args["duration_seconds"] = _video_duration(step)
    for field in ("base_image", "start_frame", "end_frame"):
        if field in step:
            args[field + "_media_id"] = resolve(step[field])
    args["reference_media_ids"] = [resolve(v) for v in step.get("refs", [])]
    return args


def _lookup(ctx: ToolContext, key: str) -> Row | None:
    try:
        return ctx.jobs.lookup(idempotency_key=key)
    except NotFoundError:
        return None


def _capture(row: Row, result: Row) -> None:
    ids = result.get("media_ids") or []
    status = result.get("status", "running")
    if status == "completed" and len(set(ids)) != row["count"]:
        status = "uncertain"
    if not ids or status not in {"completed", "running", "failed"}:
        status = "uncertain"
    row.update(status=status, job_id=result.get("job_id"), media_ids=ids)
    if status == "failed":
        items = result.get("items") or []
        _record_outcomes(row, {
            "failed_media_ids": [i["media_id"] for i in items if i.get("status") == "failed"],
            "completed_media_ids": [i["media_id"] for i in items if i.get("download_url")],
        })


async def _frame(ctx: ToolContext, store: BatchStore, record: Row, row: Row, args: Row) -> None:
    # Frame saving is a synchronous mutation without a JobStore handle. A lost
    # response must remain blocked even if a subsequent detail read failed.
    with ctx.scheduler.mutation():
        client = await ctx.manager.get()
        row["status"] = "uncertain"
        store.save(record)
        item = await client.save_video_frame(
            args["project_id"], args["video_media_id"], timestamp_seconds=args["timestamp_seconds"],
            fetch_details=False,
        )
        row["media_ids"] = [item.id] if item.id else []
        if item.id:
            row["status"] = "running"
            if item.project_id == args["project_id"] and item.media_type == "image" and item.download_url:
                row["status"] = "completed"
        store.save(record)


async def _frame_status(ctx: ToolContext, project: str, mid: str) -> str:
    """Read an existing frame only. Never repeat the save to refresh a link."""
    try:
        with ctx.scheduler.mutation():
            item = await (await ctx.manager.get()).get_media(mid)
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
            await _verify_membership(ctx, project, {mid})
    except (NotFoundError, ValidationError):
        return "uncertain"
    return "completed"


async def _submit(ctx: ToolContext, store: BatchStore, record: Row, row: Row, args: Row) -> None:
    tool = await ctx.mcp.get_tool("flow_" + row["op"])
    if tool is None:
        raise ValidationError("Generation tool unavailable.")
    row["status"] = "submitting"
    store.save(record)  # Crash boundary. Never dispatch again based solely on a missing job.
    key = row["idempotency_key"]
    try:
        if row["op"] != "extend_video":
            args["count"] = row["count"]
        result = await getattr(tool, "fn")(**args, idempotency_key=key, wait=False)
    except ToolError as exc:
        job = _lookup(ctx, key)
        if job:
            _capture(row, job)
            _capture_failure(row, exc)
        else:
            error = json.loads(str(exc))["error"]
            row["status"] = "pending" if error.get("charged") == "no" else "uncertain"
            if row["status"] == "pending":
                release_unsubmitted(record)
        store.save(record)
        raise
    _capture(row, result)
    store.save(record)


async def _recover(ctx: ToolContext, store: BatchStore, record: Row, row: Row, project: str) -> None:
    if row["op"] == "frame_save":
        row["status"] = await _frame_status(ctx, project, row["media_ids"][0])
        if row["status"] == "running":
            row["frame_checks"] = row.get("frame_checks", 0) + 1
            if row["frame_checks"] >= 3:
                row["status"] = "uncertain"  # Preserve the ID for explicit reconciliation.
        store.save(record)
        return
    if row["status"] == "submitting":
        job = _lookup(ctx, row["idempotency_key"])
        if not job:
            raise GFlowError("No durable job yet. Check the existing submission before continuing.",
                             retriable=False, next_action="reconcile")
        _capture(row, job)
        store.save(record)
    if row["status"] == "running":
        try:
            result = await _poll_saved(ctx, row)
        except ToolError as exc:
            _capture_failure(row, exc)
            store.save(record)
            raise
        _capture(row, result)
        store.save(record)


def _capture_failure(row: Row, exc: ToolError) -> None:
    # The SDK raises on failed media instead of returning a failed row.
    details = json.loads(str(exc))["error"].get("details", {})
    if set(details.get("settled_media_ids", [])).intersection(row["media_ids"]):
        _record_outcomes(row, details)


def _record_outcomes(row: Row, details: Row) -> None:
    """A settled output can be a success. Only proven total failure allows retry."""
    ids = list(dict.fromkeys(row["media_ids"]))
    failed = [m for m in ids if m in details.get("failed_media_ids", [])]
    completed = [m for m in ids if m in details.get("completed_media_ids", [])]
    row.update(
        failed_media_ids=failed, completed_media_ids=completed,
        status="failed" if not completed and len(failed) == len(ids) == row["count"] else "uncertain",
    )


async def _poll_saved(ctx: ToolContext, row: Row) -> Row:
    tool = await ctx.mcp.get_tool("flow_poll_media")
    if tool is None:
        raise ValidationError("Polling tool unavailable.")
    # JobStore retention is shorter than checkpoint retention. Only a
    # missing local job permits fallback, never an upstream read error.
    try:
        ctx.jobs.lookup(job_id=row["job_id"])
    except NotFoundError:
        result = await getattr(tool, "fn")(media_ids=row["media_ids"], wait=False)
        result = {**result, "job_id": row["job_id"]}
    else:
        result = await getattr(tool, "fn")(job_id=row["job_id"], wait=False)
    return result


async def _advance(ctx: ToolContext, store: BatchStore, project: str, record: Row, steps: list[Row]) -> Row:
    rows = record["steps"]
    for i, row in enumerate(rows):
        if row["status"] == "completed":
            continue
        if row["status"] == "pending":
            args = _arguments(steps[i], rows[:i])
            args["project_id"] = project
            if "video_media_id" in args:
                await verify_ready(ctx, project, "video", [args["video_media_id"]])
            if row["op"] == "frame_save":
                await _frame(ctx, store, record, row, args)
                break
            row["idempotency_key"] = "batch_" + digest(
                [store.identity, record["revision"], row["fingerprint"], row.get("attempt", 0)]
            )
            if "budget" in record:
                args["max_credits"] = await reserve(ctx, record, row, steps, i)
            await _submit(ctx, store, record, row, args)
        elif row["status"] in {"submitting", "running"}:
            await _recover(ctx, store, record, row, project)
        break
    return store.status()


async def _run(ctx: ToolContext, store: BatchStore, project: str, steps: list[Row],
               resume: bool, revision: int | None, cap: int | None) -> Row:
    old = store.load()
    if resume and old is None:
        raise NotFoundError("Cannot resume a missing batch. Check project_id and batch_key.")
    if old and old.get("cancelled"):
        # Never pass cancelled plans through revision, budgeting or dispatch.
        active = next((r for r in old["steps"] if r["status"] != "completed"), None)
        if resume and active and active["status"] in {"submitting", "running"}:
            await _recover(ctx, store, old, active, project)
        return store.status()
    record = revise(plan_steps(steps, old), old, revision)
    configure(record, cap, new=old is None)
    if old and not resume:
        return store.status()
    if record is not old:
        store.save(record, start=old is None)
    return await _advance(ctx, store, project, record, steps)


def register(ctx: ToolContext) -> None:
    active: set[str] = set()

    @contextmanager
    def exclusive(store: BatchStore) -> Iterator[None]:
        if store.identity in active:
            raise GFlowError("Batch is advancing. Read flow_batch_status first.",
                             retriable=False, charged="no", next_action="wait")
        active.add(store.identity)
        try:
            yield
        finally:
            active.remove(store.identity)

    async def run(project: str, key: str, steps: list[Row], resume: bool, revision: int | None,
                  cap: int | None = None) -> Row:
        store = BatchStore(ctx.resolved_profile, project, key)
        with exclusive(store):
            return await _run(ctx, store, project, steps, resume, revision, cap)

    @ctx.mcp.tool()
    @structured_tool
    async def flow_batch_submit(
        project_id: str, batch_key: str, steps: list[dict[str, Any]], max_credits: int | None = None,
    ) -> dict[str, Any]:
        """Start named generate_image, generate_video, frame_save, extend_video or edit_video steps. Advances only the first step.
        Use an explicit project ID and stable key. A duplicate submit only returns local status.
        Supply step_id, op, prompt, optional model, count, aspect_ratio, refs, image base_image
        or video duration, resolution, start_frame and end_frame. Use media UUIDs or $step_id.
        Frame, extend and edit require video_media_id (UUID or earlier single video).
        Frame uses at in seconds without prompt. Extend and edit return one video. Omit count.
        Run flow_preflight first. Optional max_credits sets an immutable cumulative estimate cap,
        including retries and revisions. Per-call limits still apply. Estimates are not billing.
        """
        return await run(project_id, batch_key, steps, False, None, max_credits)

    @ctx.mcp.tool()
    @structured_tool
    async def flow_batch_resume(
        project_id: str, batch_key: str, steps: list[dict[str, Any]], expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Resend the manifest to poll a running step or submit one pending step (may spend credits).
        While cancelled, only poll existing work. A running frame_save reads the saved ID.
        Use flow_batch_status for a read-only check. Use flow_batch_resolve for uncertain or failed steps.
        A changed manifest is rejected without the current expected_revision. Changed steps and their dependents rerun.
        """
        return await run(project_id, batch_key, steps, True, expected_revision)

    @ctx.mcp.tool()
    @structured_tool
    async def flow_batch_cancel(
        project_id: str, batch_key: str, expected_revision: int, reopen: bool = False,
    ) -> dict[str, Any]:
        """Stop new submissions locally. Already submitted work may finish and incur charges.
        While cancelled, resume only collects an existing result. Status never polls.
        Use reopen=true with the latest revision to allow a separate resume. Never clears profile pauses.
        """
        store = BatchStore(ctx.resolved_profile, project_id, batch_key)
        with exclusive(store):
            return store.cancel(expected_revision, reopen)

    @ctx.mcp.tool()
    @structured_tool
    async def flow_batch_resolve(
        project_id: str, batch_key: str, step_id: str, expected_revision: int,
        action: Literal["found", "missing", "retry"], media_ids: list[str] | None = None,
        accept_partial: bool = False,
    ) -> dict[str, Any]:
        """Resolve the current blocked step without submitting. Check project media first.
        For uncertain or orphaned submitting steps, use found with verified output IDs
        (accept_partial=true explicitly accepts fewer), or missing only after confirming
        no work exists. Use retry only when all outputs failed. Mixed outcomes are uncertain. Missing and retry allow a later
        flow_batch_resume to spend credits. Always use the latest revision.
        """
        store = BatchStore(ctx.resolved_profile, project_id, batch_key)
        with exclusive(store):
            return await resolve(ctx, store, project_id, step_id, expected_revision, action, media_ids, accept_partial)
