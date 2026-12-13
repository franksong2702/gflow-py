"""Image upscale and layer-decomposition MCP tools."""

from __future__ import annotations

from pathlib import Path
from typing import Any


from .._validate import check_image_upscale
from ._errors import structured_tool
from ._toolctx import ToolContext


def register(ctx: ToolContext) -> None:
    """Register this group's tools on ``ctx.mcp`` (called from ``create_server``)."""
    mcp = ctx.mcp
    manager = ctx.manager
    scheduler = ctx.scheduler
    _poll_soft = ctx.poll_soft
    _with_effective_project = ctx.with_effective_project
    _run_media_generation_job = ctx.run_media_generation_job
    _confine_output_path = ctx.confine_output_path

    @mcp.tool()
    @structured_tool
    @_confine_output_path
    async def flow_upsample_image(
        media_id: str,
        scale: str = "2k",
        project_id: str | None = None,
        output_path: str | None = None,
        max_credits: int | None = None,
    ) -> dict[str, Any]:
        """Synchronously upscale an image to 2K (0 Veo credits) or 4K via `SPrCad`."""
        check_image_upscale(scale)
        client = await manager.get()
        dest = Path(output_path) if output_path else None
        async with scheduler.guard("flow_upsample_image"):
            res = await client.upsample_image(
                project_id,
                media_id,
                scale=scale,
                output_path=dest,
                max_credits=max_credits,
            )
        return {k: v for k, v in res.items() if k != "data"}

    @mcp.tool()
    @structured_tool
    async def flow_decompose_image_layers(
        media_id: str,
        prompt: str | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        """Decompose an image into full-canvas raster layers (`b7qELb`, 0 Veo credits, paid Google AI plan)."""
        client = await manager.get()
        async with scheduler.guard("flow_decompose_image_layers"):
            layers = await client.decompose_image_layers(project_id, media_id, prompt=prompt)
        return {
            "media_id": media_id.strip(),
            "layer_count": len(layers),
            "layers": [layer.to_dict() for layer in layers],
        }
