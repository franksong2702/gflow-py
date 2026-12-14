"""MCP asset checks use the same read guards as batch resolution."""
from __future__ import annotations

from ._toolctx import ToolContext
from .tools_batch import MCPDriver


async def verify_ready(ctx: ToolContext, project_id: str, expected: str, ids: list[str]) -> None:
    await MCPDriver(ctx).verify(project_id, expected, ids)
