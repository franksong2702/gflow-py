"""Stateless, non-authorizing comparison of a preflight quote and a fresh quote."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from .exceptions import ValidationError


def quote_id(step: Mapping[str, Any], *, mode: str, key: str, count: int, cost: int,
             seconds: int | None) -> str:
    # Bind render choices only. Prompts, project/media IDs and account data stay out.
    refs = step.get("refs", step.get("references")) or []
    shape = {
        "mode": mode, "key": key, "count": count, "credits": cost, "seconds": seconds,
        "aspect": step.get("aspect") or step.get("aspect_ratio") or ("source" if mode == "EDIT_VIDEO" else "16:9"),
        "resolution": None if mode == "IMAGE" else step.get("resolution") or "720p",
        "references": len(refs) if isinstance(refs, list) else 1,
        "base_image": bool(step.get("base_image")),
    }
    if mode == "EDIT_VIDEO":
        end = step.get("end_time_seconds")
        shape.update(start=float(step.get("start_time_seconds") or 0), end=None if end is None else float(end))
    return hashlib.sha256(json.dumps(shape, sort_keys=True).encode()).hexdigest()


async def verify_quote(client: Any, op: str, params: dict[str, Any], expected: str) -> None:
    from .preflight import preflight_with_client

    # Translate direct MCP arguments back to the manifest vocabulary.
    step = {k: v for k, v in params.items() if v is not None}
    step.update(op=op, refs=params.get("reference_media_ids") or [],
                start_frame=params.get("start_frame_media_id"), end_frame=params.get("end_frame_media_id"),
                base_image=params.get("base_image_media_id"))
    if op == "edit_video" and step.pop("count", 1) != 1:
        raise ValidationError("Quoted edits require one output.")
    result = await preflight_with_client(client, [step], check_local_files=False, require_session=True)
    if not result["ok"] or not expected or result["steps"][0]["quote_id"] != expected:
        raise ValidationError(
            "Quote changed or unavailable. Run flow_preflight again and confirm the choice before submitting.",
            details={"reason": "quote_changed", "resubmit": False},
        )
