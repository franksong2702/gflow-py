"""State that ``create_server`` shares with the tool-group modules."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastmcp import FastMCP

from ._jobs import JobStore
from ._ratelimit import GenerationRateLimiter


@dataclass(frozen=True)
class ToolContext:
    """Everything the tool closures used to capture from ``create_server``'s local scope."""

    mcp: FastMCP
    manager: Any  # server._ClientManager (Any avoids an import cycle)
    jobs: JobStore
    rate_limiter: GenerationRateLimiter
    file_transfer: Any  # FileTransferConfig | None
    restricted: bool
    resolved_profile: str
    poll_soft: Callable[..., Any]
    with_effective_project: Callable[..., Any]
    run_media_generation_job: Callable[..., Any]
    confine_output_path: Callable[[Callable[..., Any]], Callable[..., Any]]
