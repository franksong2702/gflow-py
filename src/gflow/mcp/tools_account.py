"""Account, model catalog and project-management MCP tools."""

from __future__ import annotations

import asyncio
from typing import Any, Literal


from ..client import (
    FlowClient,
)
from ..exceptions import ValidationError
from .._mcp_pause import risk_scope
from ..paths import load_context, save_context
from ._errors import structured_tool
from ._filelink import DEFAULT_UPLOAD_TTL_SECONDS
from ._named_assets import register as register_named_assets
from ._toolctx import ToolContext
from .server import (MAX_INLINE_IMAGE_BYTES, MAX_URL_FETCH_IMAGE_BYTES, MAX_INLINE_VIDEO_BYTES, MAX_URL_FETCH_VIDEO_BYTES, _PROFILE_SWITCH_DISABLED, _serialize_media)


def register(ctx: ToolContext) -> None:
    """Register this group's tools on ``ctx.mcp`` (called from ``create_server``)."""
    mcp = ctx.mcp
    manager = ctx.manager
    scheduler = ctx.scheduler
    file_transfer = ctx.file_transfer
    restricted = ctx.restricted
    resolved_profile = ctx.resolved_profile
    _poll_soft = ctx.poll_soft
    _with_effective_project = ctx.with_effective_project
    _run_media_generation_job = ctx.run_media_generation_job
    _confine_output_path = ctx.confine_output_path

    register_named_assets(ctx)

    # ── 1. Account & Catalog Tools ───────────────────────────────────────────

    @mcp.tool()
    @structured_tool
    async def flow_account_usage(profile: str | None = None) -> dict[str, Any]:
        """Return Google Flow account identity, live AI credits, session auto-renewal telemetry, and verified limits.

        Optional `profile`: omit for the server's active profile (`default`); pass `profile="expired-test"`
        to empirically trigger a live upstream Google `ServiceLogin` / `AUTH_EXPIRED` response without
        disrupting the active `default` session.
        """
        target_profile = (profile or "").strip() or resolved_profile
        if restricted and target_profile != resolved_profile:
            raise ValidationError(_PROFILE_SWITCH_DISABLED)
        if target_profile != resolved_profile:
            with risk_scope(target_profile):
                async with FlowClient.from_storage(profile=target_profile) as temp_client:
                    user, credits = await asyncio.gather(
                        temp_client.whoami(),
                        temp_client.get_credits(),
                    )
            ctx = load_context(target_profile)
            return {
                "profile": target_profile,
                "active_project_id": ctx.get("project_id"),
                "file_transfer_active": file_transfer is not None,
                "download_link_ttl_seconds": (
                    file_transfer.download_ttl_seconds if file_transfer is not None else None
                ),
                "user": user.to_dict(),
                "credits": credits.to_dict(),
            }

        client = await manager.get()
        with scheduler.session():
            user, credits = await asyncio.gather(client.whoami(), client.get_credits())
        ctx = load_context(resolved_profile)
        return {
            "profile": resolved_profile,
            "active_project_id": ctx.get("project_id"),
            "file_transfer_active": file_transfer is not None,
            "download_link_ttl_seconds": (
                file_transfer.download_ttl_seconds if file_transfer is not None else None
            ),
            "user": user.to_dict(),
            "credits": credits.to_dict(),
            "session_renewal": manager.renewal_telemetry(),
            "verified_limits": {
                "inline_base64_upload_max_bytes": MAX_INLINE_IMAGE_BYTES,
                "url_or_upload_link_max_bytes": MAX_URL_FETCH_IMAGE_BYTES,
                "inline_video_base64_upload_max_bytes": MAX_INLINE_VIDEO_BYTES,
                "video_url_or_upload_link_max_bytes": MAX_URL_FETCH_VIDEO_BYTES,
                "upload_link_ttl_seconds": DEFAULT_UPLOAD_TTL_SECONDS,
                "download_link_ttl_seconds": (
                    file_transfer.download_ttl_seconds if file_transfer is not None else 86400
                ),
                "scene_export_retention_seconds": 604800,
                "job_idempotency_retention_seconds": 604800,
                "max_concurrent_video_generations_per_account": 4,
                "max_batch_count_per_call": 4,
                "max_reference_images_per_video": 3,
                "max_concurrent_http_uploads": 4,
                "max_concurrent_http_downloads": 4,
            },
        }

    @mcp.tool()
    @structured_tool
    async def flow_list_models(
        kind: Literal["video", "image", "audio"] | None = None,
    ) -> list[dict[str, Any]]:
        """List available Google Flow video (Veo 3.1 / Omni 1.2) and image (Nano Banana) models."""
        with scheduler.mutation():
            client = await manager.get()
            models = await client.list_models(kind=kind)
        return [m.to_dict() for m in models]

    # ── 2. Project Management Tools ──────────────────────────────────────────

    @mcp.tool()
    @structured_tool
    async def flow_project_list(limit: int = 30, profile: str | None = None) -> dict[str, Any]:
        """List recent Google Flow projects and report the active default project."""
        if limit < 1:
            raise ValidationError("limit must be >= 1.")
        target_profile = (profile or "").strip() or resolved_profile
        if restricted and target_profile != resolved_profile:
            raise ValidationError(_PROFILE_SWITCH_DISABLED)
        if target_profile != resolved_profile:
            with risk_scope(target_profile):
                async with FlowClient.from_storage(profile=target_profile) as temp_client:
                    projects = await temp_client.list_projects(limit=limit)
            ctx = load_context(target_profile)
            return {
                "profile": target_profile,
                "active_project_id": ctx.get("project_id"),
                "count": len(projects),
                "projects": [p.to_dict() for p in projects],
            }
        client = await manager.get()
        with scheduler.session():
            projects = await client.list_projects(limit=limit)
        ctx = load_context(resolved_profile)
        return {
            "active_project_id": ctx.get("project_id"),
            "count": len(projects),
            "projects": [p.to_dict() for p in projects],
        }

    @mcp.tool()
    @structured_tool
    async def flow_project_create(
        title: str = "Untitled project",
        set_active: bool = True,
    ) -> dict[str, Any]:
        """Create a new Google Flow project and optionally make it the active default project."""
        client = await manager.get()
        with scheduler.mutation():
            proj = await client.create_project(title)
        if set_active:
            ctx = load_context(resolved_profile)
            ctx["project_id"] = proj.id
            ctx["project_title"] = proj.title
            save_context(ctx, resolved_profile)
        return {
            "project": proj.to_dict(),
            "active_project_id": (
                proj.id if set_active else load_context(resolved_profile).get("project_id")
            ),
        }

    @mcp.tool()
    @structured_tool
    async def flow_project_use(project_id: str) -> dict[str, Any]:
        """Set the active Google Flow project (accepts full UUID, unique prefix, or exact title)."""
        client = await manager.get()
        with scheduler.session():
            proj = await client.get_project(project_id)
        ctx = load_context(resolved_profile)
        ctx["project_id"] = proj.id
        ctx["project_title"] = proj.title
        save_context(ctx, resolved_profile)
        return {"active_project": proj.to_dict()}

    @mcp.tool()
    @structured_tool
    async def flow_project_rename(project_id: str, new_title: str) -> dict[str, Any]:
        """Rename an existing Google Flow project."""
        if not new_title.strip():
            raise ValidationError("new_title must not be empty.")
        client = await manager.get()
        with scheduler.mutation():
            proj = await client.rename_project(project_id, new_title)
        return proj.to_dict()

    @mcp.tool()
    @structured_tool
    async def flow_project_delete(project_id: str, confirm: bool = False) -> dict[str, Any]:
        """Delete a Google Flow project. Requires `confirm=True`; otherwise returns a preview."""
        client = await manager.get()
        if confirm:
            scheduler.check_mutation()
        with scheduler.session():
            proj = await client.get_project(project_id)
        if not confirm:
            return {
                "status": "needs_confirmation",
                "message": (
                    f"Re-run flow_project_delete with confirm=True to permanently delete "
                    f"'{proj.title}' ({proj.id})."
                ),
                "project": proj.to_dict(),
            }
        with scheduler.mutation():
            await client.delete_project(proj.id)
        ctx = load_context(resolved_profile)
        if ctx.get("project_id") == proj.id:
            ctx.pop("project_id", None)
            ctx.pop("project_title", None)
            save_context(ctx, resolved_profile)
        return {"status": "deleted", "project_id": proj.id, "title": proj.title}

    @mcp.tool()
    @structured_tool
    async def flow_project_contents(project_id: str | None = None) -> dict[str, Any]:
        """Inspect all workflows, generated images/videos, and Scene Builder timelines in a project."""
        client = await manager.get()
        with scheduler.session():
            contents = await client.get_project_contents(project_id)
        return {
            "project_id": contents.project_id,
            "workflow_count": len(contents.workflows),
            "media_count": len(contents.media),
            "scene_count": len(contents.scenes),
            "workflows": [w.to_dict() for w in contents.workflows],
            "media": [_serialize_media(m, file_transfer) for m in contents.media],
            "scenes": [s.to_dict() for s in contents.scenes],
        }
