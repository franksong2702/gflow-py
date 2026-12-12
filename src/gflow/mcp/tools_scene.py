"""Scene Builder storyboarding and MP4 export MCP tools."""

from __future__ import annotations

import shutil
import time
from pathlib import Path
from typing import Any


from ..exceptions import ValidationError
from ..media_probe import measure_mp4_dimensions
from ._errors import structured_tool
from ._toolctx import ToolContext
from .server import (_params_fingerprint)


def register(ctx: ToolContext) -> None:
    """Register this group's tools on ``ctx.mcp`` (called from ``create_server``)."""
    mcp = ctx.mcp
    manager = ctx.manager
    scheduler = ctx.scheduler
    jobs = ctx.jobs
    file_transfer = ctx.file_transfer
    _poll_soft = ctx.poll_soft
    _with_effective_project = ctx.with_effective_project
    _run_media_generation_job = ctx.run_media_generation_job
    _confine_output_path = ctx.confine_output_path

    from ._scene_export import register_export_step

    register_export_step(ctx)

    # ── 5. Scene Builder Storyboarding & MP4 Export Tools ────────────────────

    @mcp.tool()
    @structured_tool
    async def flow_scene_list(project_id: str | None = None) -> list[dict[str, Any]]:
        """List all Scene Builder multi-clip timelines in a Flow project."""
        with scheduler.mutation():
            client = await manager.get()
            scenes = await client.list_scenes(project_id)
        return [s.to_dict() for s in scenes]

    @mcp.tool()
    @structured_tool
    async def flow_scene_get(scene_id: str, project_id: str | None = None) -> dict[str, Any]:
        """Inspect ordered clips and trim timestamps inside a Scene Builder timeline."""
        with scheduler.mutation():
            client = await manager.get()
            scene = await client.get_scene(project_id, scene_id)
        return scene.to_dict()

    @mcp.tool()
    @structured_tool
    async def flow_scene_create(
        title: str = "Untitled scene",
        aspect_ratio: str = "16:9",
        clip_ids: list[str] | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a new Scene Builder timeline, optionally pre-populated with `workflow_id` or `media_id` clips."""
        client = await manager.get()
        with scheduler.mutation():
            scene = await client.create_scene(
                project_id,
                title=title,
                aspect_ratio=aspect_ratio,
                clip_ids=clip_ids,
            )
        return scene.to_dict()

    @mcp.tool()
    @structured_tool
    async def flow_scene_rename(
        scene_id: str,
        new_title: str,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        """Rename a Scene Builder timeline."""
        if not new_title.strip():
            raise ValidationError("new_title must not be empty.")
        client = await manager.get()
        with scheduler.mutation():
            scene = await client.rename_scene(project_id, scene_id, new_title)
        return scene.to_dict()

    @mcp.tool()
    @structured_tool
    async def flow_scene_add_clips(
        scene_id: str,
        clip_ids: list[str],
        position: int | None = None,
        start_time_seconds: float | None = None,
        end_time_seconds: float | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        """Append or insert video clips (`media_id` or `workflow_id`) into a Scene Builder timeline."""
        if not clip_ids:
            raise ValidationError("clip_ids must not be empty.")
        client = await manager.get()
        with scheduler.mutation():
            scene = await client.add_scene_clips(
                project_id,
                scene_id,
                clip_ids,
                position=position,
                start_time_seconds=start_time_seconds,
                end_time_seconds=end_time_seconds,
            )
        return scene.to_dict()

    @mcp.tool()
    @structured_tool
    async def flow_scene_reorder_clip(
        scene_id: str,
        from_index: int,
        to_index: int,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        """Move a clip from 0-based `from_index` to `to_index` in a Scene Builder timeline."""
        client = await manager.get()
        with scheduler.mutation():
            scene = await client.reorder_scene_clip(project_id, scene_id, from_index, to_index)
        return scene.to_dict()

    @mcp.tool()
    @structured_tool
    async def flow_scene_trim_clip(
        scene_id: str,
        clip_index: int,
        start_time_seconds: float | None = None,
        end_time_seconds: float | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        """Adjust in/out trim timestamps (`start_time_seconds` / `end_time_seconds`) of clip `clip_index`."""
        client = await manager.get()
        with scheduler.mutation():
            scene = await client.trim_scene_clip(
                project_id,
                scene_id,
                clip_index,
                start_time_seconds=start_time_seconds,
                end_time_seconds=end_time_seconds,
            )
        return scene.to_dict()

    @mcp.tool()
    @structured_tool
    async def flow_scene_remove_clip(
        scene_id: str,
        clip_index: int,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        """Remove the clip at 0-based `clip_index` from a Scene Builder timeline."""
        client = await manager.get()
        with scheduler.mutation():
            scene = await client.remove_scene_clip(project_id, scene_id, clip_index)
        return scene.to_dict()

    @mcp.tool()
    @structured_tool
    @_confine_output_path
    async def flow_scene_export_mp4(
        scene_id: str,
        output_path: str | None = None,
        project_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Render and stitch a Scene Builder timeline into a single continuous MP4 video.

        Saves the stitched MP4 on server disk (`~/.gflow/exports/`, 7-day retention) and returns
        a 24-hour signed HTTPS `download_link` + exact `file_size_bytes` and `sha256` checksum so
        remote VM callers can pull and verify byte-exactness directly without human relay.
        """
        from ._fileroutes import compute_file_checksum, get_exports_dir, prune_expired_exports

        prune_expired_exports()
        client = await manager.get()

        async def _do_export(jid: str) -> dict[str, Any]:
            ts = int(time.time())
            export_fname = f"gflow_scene_{scene_id.strip()[:8]}_{ts}_{jid[-6:]}.mp4"
            managed_copy = get_exports_dir() / export_fname
            async with scheduler.guard("flow_scene_export_mp4", job_id=jid):
                upstream_url, saved = await client.export_scene_mp4(
                    project_id,
                    scene_id,
                    output_path=managed_copy,
                )
            assert saved is not None
            if output_path is not None:
                custom_dest = Path(output_path).expanduser()
                if custom_dest.is_dir():
                    custom_dest = custom_dest / export_fname
                custom_dest.parent.mkdir(parents=True, exist_ok=True)
                if custom_dest.resolve() != saved.resolve():
                    shutil.copyfile(saved, custom_dest)

            size_bytes, sha_hex = compute_file_checksum(saved)
            measured = measure_mp4_dimensions(saved.read_bytes())
            return {
                "kind": "scene_export",
                "profile": ctx.resolved_profile,
                "status": "completed",
                "scene_id": scene_id.strip(),
                "export_filename": export_fname,
                "saved_path": str(saved),
                "upstream_mp4_url": upstream_url,
                "file_size_bytes": size_bytes,
                "sha256": sha_hex,
                "dimensions_source": "measured_mp4" if measured else None,
                "measured_width": measured[0] if measured else None,
                "measured_height": measured[1] if measured else None,
            }

        record, replayed = await jobs.submit_or_reuse(
            op="scene_export",
            idempotency_key=idempotency_key,
            submit_fn=_do_export,
            params_fingerprint=_params_fingerprint(
                _with_effective_project(
                    {"scene_id": scene_id.strip(), "project_id": project_id, "output_path": output_path}
                )
            ),
        )
        if record.get("profile", ctx.resolved_profile) != ctx.resolved_profile:
            raise ValidationError("Export belongs to another profile.")
        result = {
            **record,
            "idempotent_replay": replayed,
        }
        if file_transfer is not None and record.get("export_filename"):
            result.update(file_transfer.download_link_for_export(str(record["export_filename"])))
        return result
