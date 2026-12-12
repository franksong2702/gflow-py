"""Caller-driven scene export. Only an explicit start may create a render."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import math
import os
import re
import tempfile
import time
from typing import Any

from .._proto import build_export_scene_start_req
from ..exceptions import GFlowError, GenerationError, NotFoundError, RateLimitedError, ValidationError
from ..media_probe import _iter_boxes, detect_video_mime, measure_mp4_dimensions
from ._errors import structured_tool
from ._fileroutes import get_exports_dir, prune_expired_exports
from ._jobs import JOB_RETENTION_SECONDS, _outcome_unknown
from ._toolctx import ToolContext
from .server import _params_fingerprint

Row = dict[str, Any]
_INTERVAL = 3


def _now() -> float:
    return time.time()


def public_export(ctx: ToolContext, record: Row) -> Row:
    """The upstream handle and managed path stay private, even via flow_poll_media."""
    fields = ("job_id", "status", "scene_id", "project_id", "next_action", "export_filename",
              "sha256", "file_size_bytes", "measured_width", "measured_height", "dimensions_source")
    result = {k: record[k] for k in fields if k in record}
    if record["status"] in ("running", "timed_out"):
        result["retry_after_seconds"] = max(0, math.ceil(record.get("poll_after", 0) - _now()))
    if record.get("export_filename"):
        path = get_exports_dir() / record["export_filename"]
        if path.is_symlink() or not path.is_file() or path.stat().st_size != record["file_size_bytes"]:
            raise NotFoundError("Managed export missing or changed. Check the original cut before starting again.")
    if record.get("export_filename") and ctx.file_transfer:
        result.update(ctx.file_transfer.download_link_for_export(record["export_filename"]))
    return result


async def _start(ctx: ToolContext, pid: str, sid: str, key: str, fingerprint: str) -> Row:
    async def submit(jid: str) -> Row:
        async with ctx.scheduler.guard("flow_scene_export_step", job_id=jid):
            client = await ctx.manager.get()
            scene = await client.get_scene(pid, sid)
            if scene.id != sid or scene.project_id != pid or any(not c.primary_media_id for c in scene.clips):
                raise ValidationError("Check the scene project and each clip's primary media ID before exporting.")
            request = build_export_scene_start_req(scene.clips)
            meta = dict(kind="scene_export", step_export=True, profile=ctx.resolved_profile,
                        project_id=pid, scene_id=sid)
            ctx.scheduler.check_mutation()
            await ctx.jobs.claim_export(jid, key, fingerprint, meta)
            try:
                handle = await client._start_scene_export(pid, request)
            except Exception as exc:
                if isinstance(exc, GFlowError):
                    exc.details["job_id"] = jid
                    if exc.next_action == "retry":
                        exc.next_action, exc.retriable = "reconcile", False
                    # guard() already retains ambiguous submissions.
                    if not _outcome_unknown(exc):
                        ctx.scheduler.track(jid, ["export:" + jid])
                    raise
                raise GenerationError("Start outcome unknown. Check the existing export.", retriable=False) from exc
            ctx.scheduler.track(jid, ["export:" + jid])
            return dict(meta, status="running", export_handle=handle, poll_after=_now() + _INTERVAL)

    record, _ = await ctx.jobs.submit_or_reuse(
        op="scene_export", idempotency_key=key, params_fingerprint=fingerprint, submit_fn=submit,
    )
    return record


async def _download(client: Any, value: str) -> bytes:
    if value.startswith("https://"):
        try:
            data, _ = await client._rpc.download_bytes(value)
            return data
        except RateLimitedError:
            raise
        except GFlowError as exc:
            raise GFlowError("MP4 download failed. Poll the same export again.", next_action="wait") from exc
    try:
        return base64.b64decode(value, validate=True)
    except ValueError as exc:
        raise GenerationError("Invalid MP4 payload. Check the existing export.") from exc


def _save(jid: str, data: bytes) -> Row:
    if detect_video_mime(data) != ("video/mp4", ".mp4"):
        raise GenerationError("Export did not return MP4 content. Check the existing export.")
    dimensions = measure_mp4_dimensions(data)
    if not dimensions or not any(t == b"mdat" and end > start for t, start, end in _iter_boxes(data, 0, len(data))):
        raise GenerationError("Incomplete MP4. Check the existing export.")
    prune_expired_exports()
    dest = get_exports_dir() / f"gflow_scene_{jid}.mp4"
    tmp = tempfile.NamedTemporaryFile(dir=dest.parent, delete=False)
    try:
        with tmp:
            tmp.write(data)
        os.replace(tmp.name, dest)
    finally:
        if os.path.exists(tmp.name):
            os.unlink(tmp.name)
    return dict(
        status="completed", export_handle=None, export_filename=dest.name, saved_path=str(dest),
        sha256=hashlib.sha256(data).hexdigest(), file_size_bytes=len(data),
        measured_width=dimensions[0], measured_height=dimensions[1], dimensions_source="measured_mp4",
    )


async def _read(ctx: ToolContext, record: Row) -> Row:
    with ctx.scheduler.mutation():
        client = await ctx.manager.get()
        state, value = await client._poll_scene_export(record["project_id"], record["export_handle"])
        if state in (4, 5, 7):
            return {"status": "failed", "export_handle": None}
        if state in (3, None) and value:
            data = await _download(client, value)
            return await asyncio.to_thread(_save, record["job_id"], data)
        return {"status": "running", "poll_after": _now() + _INTERVAL}


async def _poll(ctx: ToolContext, record: Row) -> Row:
    jid = record["job_id"]
    if record["status"] not in ("running", "timed_out") or _now() < record["poll_after"]:
        return record
    ctx.scheduler.check_mutation()
    if not await ctx.jobs.update_job(jid, {"poll_after": _now() + _INTERVAL}):
        raise NotFoundError("Export no longer retained. Check the original job.")
    try:
        update = await _read(ctx, record)
    except RateLimitedError as exc:
        delay = exc.details.get("cooldown_remaining_seconds", _INTERVAL)
        await ctx.jobs.update_job(jid, {"poll_after": _now() + max(_INTERVAL, delay)})
        raise
    updated = await ctx.jobs.update_job(jid, update)
    if not updated:
        raise NotFoundError("Export expired during polling. Check the scene before starting another render.")
    if updated["status"] in ("completed", "failed"):
        ctx.scheduler.release_resolved(jid)
    return updated


def register_export_step(ctx: ToolContext) -> None:
    active: set[str] = set()

    @ctx.mcp.tool()
    @structured_tool
    async def flow_scene_export_step(
        project_id: str, scene_id: str, idempotency_key: str, start: bool = False,
    ) -> dict[str, Any]:
        """Export a scene with restart recovery. Use the full project UUID and a unique key per cut.
        Set start=true once. Repeat with start=false to poll once after retry_after_seconds.
        A poll never starts a render. Stop on failed or uncertain and check the project.
        """
        key, sid, pid = idempotency_key.strip(), scene_id.strip(), project_id.strip()
        valid_project = re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", pid)
        if not key or not sid or not valid_project:
            raise ValidationError("Provide a full project UUID, scene ID and stable idempotency key.")
        if key in active:
            raise GFlowError("Export is advancing. Wait before checking it again.", next_action="wait")
        active.add(key)
        try:
            return await _step(ctx, pid, sid, key, start)
        finally:
            active.remove(key)


async def _step(ctx: ToolContext, pid: str, sid: str, key: str, start: bool) -> Row:
    fingerprint = _params_fingerprint(dict(project_id=pid, scene_id=sid, step_export=True))
    assert fingerprint
    record = ctx.jobs.by_operation("scene_export", key)
    if record is None:
        if not start:
            raise NotFoundError("Export key missing or expired. Check the original job before starting a render.")
        record = await _start(ctx, pid, sid, key, fingerprint)
    elif record.get("profile") != ctx.resolved_profile or record.get("params_fingerprint") != fingerprint:
        raise ValidationError("Export key belongs to another profile, project, scene or export mode.")
    elif time.time() - record["created_at_epoch"] > JOB_RETENTION_SECONDS:
        raise NotFoundError("Export expired. Check the original job.")
    elif not start:
        record = await _poll(ctx, record)
    return public_export(ctx, record)
