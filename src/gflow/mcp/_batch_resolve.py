"""Explicitly reconcile a blocked generation without submitting anything."""

from __future__ import annotations

from .._stats import event
from .._batch_resolution import check_action, check_outputs, verify_media, verify_membership
from ..types import MediaItem, ProjectContents

from ..exceptions import NotFoundError, ValidationError
from ._batch import BatchStore, Row, output_kind
from ._toolctx import ToolContext


def _blocked(ctx: ToolContext, record: Row, step_id: str, revision: int, action: str) -> Row:
    if revision != record["revision"]:
        raise ValidationError("Stale revision. Read flow_batch_status first.")
    step = next((s for s in record["steps"] if s["status"] != "completed"), None)
    if not step or step["step_id"] != step_id:
        raise ValidationError("Only the current blocked step can be resolved.")
    check_action(step["status"], action)
    if step["status"] == "submitting":
        key = step["idempotency_key"]
        if ctx.jobs.is_submitting(step["op"], key):
            raise ValidationError("Submission is still in flight. Wait for it to settle.")
        try:
            ctx.jobs.lookup(idempotency_key=key)
        except NotFoundError:
            pass
        else:
            raise ValidationError("A durable job exists. Use flow_batch_resume to recover it.")
    return step


async def _contents(ctx: ToolContext, project: str) -> ProjectContents:
    with ctx.scheduler.mutation():
        return await (await ctx.manager.get()).get_project_contents(project)


async def verify_ready(ctx: ToolContext, project_id: str, expected: str, ids: list[str]) -> None:
    async def read(mid: str) -> MediaItem:
        with ctx.scheduler.mutation():
            return await (await ctx.manager.get()).get_media(mid)

    await verify_media(project_id, expected, ids, read, lambda pid: _contents(ctx, pid))


async def _verify_membership(ctx: ToolContext, project_id: str, ids: set[str]) -> None:
    verify_membership(await _contents(ctx, project_id), project_id, ids)


def _invalidate_dependents(rows: list[Row], step_id: str) -> None:
    affected = {step_id}
    for row in rows:
        if affected.intersection(row["dependencies"]):
            affected.add(row["step_id"])
            _reset(row)


def _reset(row: Row) -> None:
    for field in ("frame_checks", "job_id", "idempotency_key", "accepted_partial", "failed_media_ids", "completed_media_ids"):
        row.pop(field, None)
    row.update(status="pending", media_ids=[])


async def resolve(
    ctx: ToolContext, store: BatchStore, project_id: str, step_id: str,
    expected_revision: int, action: str, media_ids: list[str] | None, accept_partial: bool,
) -> Row:
    record = store.load()
    if not record:
        raise NotFoundError("No batch for this profile, project and key.")
    if record.get("cancelled"):
        raise ValidationError("Reopen the cancelled batch before resolving.")
    row = _blocked(ctx, record, step_id, expected_revision, action)
    job_id = row.get("job_id")
    if action == "found":
        ids = media_ids or []
        used = {mid for other in record["steps"] if other is not row for mid in other["media_ids"]}
        check_outputs(ids, row["count"], accept_partial, used)
        await verify_ready(ctx, project_id, output_kind(row["op"]), ids)
        row.pop("failed_media_ids", None)
        row.pop("completed_media_ids", None)
        row.update(status="completed", media_ids=ids, accepted_partial=len(ids) < row["count"])
    else:
        if media_ids is not None or accept_partial:
            raise ValidationError("Only found accepts media_ids or accept_partial.")
        _reset(row)
        row["attempt"] = row.get("attempt", 0) + 1
    _invalidate_dependents(record["steps"], step_id)
    record["revision"] += 1
    store.save(record, resolution=True)
    event(ctx.resolved_profile, "resolved_" + action)
    if job_id:
        ctx.scheduler.release_resolved(job_id)
    return store.status()
