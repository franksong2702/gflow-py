"""Model defaults and dated generation policy shared by CLI, SDK and MCP."""
from datetime import date, datetime, timezone

IMAGE = "3"
VIDEO = "omni"
VIDEO_EDIT = VIDEO
EXTENSION_SECONDS = 8
NB_PRO_RETIREMENT = "2026-12-22"


def generation_seconds(model: str) -> int:
    from ._proto.models import OMNI_VIDEO_ALIASES

    return 4 if model.strip().lower() in OMNI_VIDEO_ALIASES else 8



def _utc_today() -> date:
    return datetime.now(timezone.utc).date()


def pro_retired() -> bool:
    return _utc_today() >= date.fromisoformat(NB_PRO_RETIREMENT)
