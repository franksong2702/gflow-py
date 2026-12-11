"""JSPB sparse-array helpers and the shared client-context / prompt envelopes."""

from __future__ import annotations

import math
from typing import Any

from .rpc_ids import FLOW_TOOL_ID

# ── JSPB Sparse Array Helper ─────────────────────────────────────────────────


def jspb_msg(fields: dict[int, Any]) -> list[Any]:
    """Build a 0-offset Closure JSPB JSON array from 1-based protobuf field numbers."""
    active = {k: v for k, v in fields.items() if v is not None}
    if not active:
        return []
    max_field = max(active)
    arr: list[Any] = [None] * max_field
    for k, v in active.items():
        arr[k - 1] = v
    return arr


def _safe_get(obj: Any, idx: int, default: Any = None) -> Any:
    if isinstance(obj, list) and 0 <= idx < len(obj):
        val = obj[idx]
        return default if val is None else val
    return default


def duration_to_pb(seconds: float | int) -> list[int]:
    whole = int(math.floor(float(seconds)))
    nanos = int(round((float(seconds) - whole) * 1_000_000_000))
    if nanos >= 1_000_000_000:
        whole += 1
        nanos -= 1_000_000_000
    return [whole, nanos] if nanos else [whole]


def pb_to_seconds(pb: Any) -> float | None:
    if not isinstance(pb, list) or not pb:
        return None
    sec = float(pb[0] or 0)
    nanos = float(pb[1] or 0) if len(pb) > 1 else 0.0
    return round(sec + nanos / 1_000_000_000.0, 3)



# ── Request Payload Builders ─────────────────────────────────────────────────


def build_client_context(
    project_id: str | None = None,
    *,
    recaptcha_token: str | None = None,
    collection_id: str | None = None,
    workflow_id: str | None = None,
) -> list[Any]:
    token_msg = jspb_msg({1: recaptcha_token, 2: 1}) if recaptcha_token else None
    return jspb_msg(
        {
            2: FLOW_TOOL_ID,
            5: collection_id,
            6: project_id,
            8: workflow_id,
            11: token_msg,
        }
    )


def build_structured_prompt(prompt: str) -> list[Any]:
    """Build Closure JSPB structured prompt (`[[[prompt]]]`)."""
    return [[[prompt]]]
