"""Model defaults and dated generation policy shared by CLI, SDK and MCP."""
from datetime import date, datetime, timezone

# Preserve the existing single-call MCP exception until a common default is selected.
IMAGE = "3"
VIDEO = "fast"
MCP_SINGLE_VIDEO = "omni"
VIDEO_EDIT = "omni"

NB_PRO_RETIREMENT = "2026-12-22"


def _utc_today() -> date:
    return datetime.now(timezone.utc).date()


def pro_retired() -> bool:
    return _utc_today() >= date.fromisoformat(NB_PRO_RETIREMENT)
