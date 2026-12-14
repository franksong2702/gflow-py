"""Compatibility adapter for callers with a ToolContext."""
from .._batch_budget import configure, release_unsubmitted, reserve as _reserve
from ._batch import Row
from ._toolctx import ToolContext

__all__ = ["configure", "release_unsubmitted", "reserve"]


async def reserve(ctx: ToolContext, record: Row, row: Row, steps: list[Row], index: int) -> int:
    from .tools_batch import MCPDriver
    return await _reserve(MCPDriver(ctx), record, row, steps, index)
