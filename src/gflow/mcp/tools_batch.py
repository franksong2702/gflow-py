"""MCP transport for the shared, caller-driven batch engine."""
from __future__ import annotations

import json
from typing import Any, Literal

from fastmcp.exceptions import ToolError

from .._batch_engine import Driver, _arguments as _arguments, run as run_batch
from .._batch_lock import exclusive
from ..exceptions import NotFoundError, ValidationError
from ._batch import BatchStore, Row
from .._batch_resolve import resolve
from ._errors import structured_tool
from ._toolctx import ToolContext


class MCPDriver(Driver):
    source = "mcp"

    def __init__(self, ctx: ToolContext):
        self.ctx = ctx

    async def client(self):
        return await self.ctx.manager.get()

    def guard(self, count: int = 0):
        return self.ctx.scheduler.mutation(render_count=count)

    def lookup(self, key: str) -> Row | None:
        try:
            return self.ctx.jobs.lookup(idempotency_key=key)
        except NotFoundError:
            return None

    def check_orphan(self, row: Row) -> None:
        key = row["idempotency_key"]
        if self.ctx.jobs.is_submitting(row["op"], key):
            raise ValidationError("Submission is still in flight. Wait for it to settle.")
        if self.lookup(key):
            raise ValidationError("A durable job exists. Use flow_batch_resume to recover it.")

    async def sync(self, record: Row) -> None:
        # CLI can settle a running job but must not edit the live MCP job file.
        for jid, entry in record.pop("_settled_jobs", {}).items():
            try:
                job = self.ctx.jobs.lookup(job_id=jid)
            except NotFoundError:
                continue
            if job.get("idempotency_key") != entry["key"]:
                continue
            if entry["status"] in {"completed", "failed"}:
                if job.get("media_ids") != entry["media_ids"]:
                    continue
                if job["status"] == "running":
                    await self.ctx.jobs.update_job(jid, {"status": entry["status"]})
            self.release(jid)

    def release(self, job_id: str) -> None:
        self.ctx.scheduler.release_resolved(job_id)

    def error(self, exc: Exception) -> Row:
        if isinstance(exc, ToolError):
            return json.loads(str(exc))["error"]
        return super().error(exc)

    async def submit(self, row: Row, args: Row) -> Row:
        tool = await self.ctx.mcp.get_tool("flow_" + row["op"])
        if tool is None:
            raise ValidationError("Generation tool unavailable.")
        if row["op"] != "extend_video":
            args["count"] = row["count"]
        return await getattr(tool, "fn")(**args, idempotency_key=row["idempotency_key"], wait=False)

    async def poll(self, row: Row) -> Row:
        return await _poll_saved(self.ctx, row)


async def _poll_saved(ctx: ToolContext, row: Row) -> Row:
    tool = await ctx.mcp.get_tool("flow_poll_media")
    if tool is None:
        raise ValidationError("Polling tool unavailable.")
    # JobStore retention is shorter than checkpoint retention. Only a
    # missing local job permits fallback, never an upstream read error.
    if not row.get("job_id"):
        return await getattr(tool, "fn")(media_ids=row["media_ids"], wait=False)
    try:
        ctx.jobs.lookup(job_id=row["job_id"])
    except NotFoundError:
        result = await getattr(tool, "fn")(media_ids=row["media_ids"], wait=False)
        result = {**result, "job_id": row["job_id"]}
    else:
        result = await getattr(tool, "fn")(job_id=row["job_id"], wait=False)
    return result


def register(ctx: ToolContext) -> None:
    async def run(project: str, key: str, steps: list[Row], resume: bool, revision: int | None,
                  cap: int | None = None) -> Row:
        store = BatchStore(ctx.resolved_profile, project, key)
        with exclusive(store.path):
            return await run_batch(MCPDriver(ctx), store, project, steps, resume, revision, cap)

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
        Run flow_preflight first. Set expected_quote on each generate_image or generate_video
        step to its approved quote_id. Optional max_credits sets an immutable cumulative estimate cap,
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
        with exclusive(store.path):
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
        with exclusive(store.path):
            return await resolve(MCPDriver(ctx), store, project_id, step_id, expected_revision, action, media_ids, accept_partial)
