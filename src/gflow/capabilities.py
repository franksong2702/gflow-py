"""Discover preflight model aliases without submitting sample generations."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any, Literal

from ._proto.models import LITE_KEYS, IMAGE_ASPECT_RATIOS, VIDEO_ASPECT_RATIOS
from ._model_policy import NB_PRO_RETIREMENT, pro_retired
from ._validate import (
    MAX_COUNT, MAX_EDIT_VIDEO_SECONDS, MAX_REFERENCES, MIN_EDIT_VIDEO_SECONDS,
    MAX_NB3_REFERENCES,
    check_edit_request, check_image_request, check_video_request,
)
from .exceptions import ValidationError
from .types import ModelVariant

ALIASES = {"image": ("3", "2.1", "lite", "pro"), "video": ("omni", "lite", "fast", "quality")}
_MODES = ("TEXT", "START_FRAME", "START_END_FRAMES", "REFERENCES", "EXTEND_VIDEO", "EDIT_VIDEO")
DOCUMENTATION = {"source": "https://support.google.com/flow/answer/16352836?hl=en", "checked_on": "2026-12-12"}


def documented_mode(model: str, mode: str) -> dict[str, Any]:
    """A dated snapshot of product support, independent of the client and account."""
    if mode == "IMAGE":
        if model == "3":
            return {"supported": True, "native_resolutions": ["1K", "2K"], "max_references": MAX_NB3_REFERENCES,
                    "2K_requires_subscription": True, "style_presets": True}
        if model == "pro":
            return {"supported": not pro_retired(), "plan": "Ultra", "retirement_date": NB_PRO_RETIREMENT}
        return {"supported": True, "quota_pool": "nano_banana_2_shared"}
    if model == "lite":
        if mode in ("EXTEND_VIDEO", "EDIT_VIDEO"):
            return {"supported": False}
        return {"supported": True, "seconds": [8] if mode == "REFERENCES" else [4, 6, 8]}
    if model == "omni":
        if mode == "START_END_FRAMES":
            # The page lists "Frames to Video" for Omni but, unlike Lite, not "First and last".
            return {"supported": None, "note": "Frames to Video is listed; first-and-last frame control is not stated."}
        if mode == "EXTEND_VIDEO":
            return {"supported": True, "subscription_required": True, "seconds": list(range(3, 11))}
        return {"supported": True, "free_seconds": list(range(3, 11)), "paid_seconds": list(range(3, 16))}
    return {"supported": None, "note": "Not covered by this documentation snapshot."}


def _variants(model: str, mode: str, keys: set[str] | None) -> dict[int | None, str]:
    """Probe local validators, using the same landscape 720p defaults as preflight."""
    if mode == "IMAGE":
        try:
            return {None: check_image_request(model, aspect_ratio="16:9", valid_keys=keys)}
        except ValidationError:
            return {}  # e.g. an alias that was retired: report it as unsupported, don't fail the report
    if mode == "EDIT_VIDEO":
        try:
            key = check_edit_request(model, prompt="preview", resolution="720p", valid_keys=keys)
        except ValidationError:
            return {}
        return {None: key}

    variants: dict[int | None, str] = {}
    for seconds in range(3, 16):
        try:
            plan = check_video_request(
                model, aspect_ratio="16:9", resolution="720p", duration_seconds=seconds,
                start=mode in ("START_FRAME", "START_END_FRAMES"), end=mode == "START_END_FRAMES",
                n_references=int(mode == "REFERENCES"),
                mode="EXTEND_VIDEO" if mode == "EXTEND_VIDEO" else None, valid_keys=keys,
            )
        except ValidationError:
            continue
        variants[seconds] = plan.model_key
    return variants


def catalog_status(evidence: set[bool | None] | None) -> str:
    """Summarize flags for one exact key in a loaded catalog of the requested kind."""
    if not evidence:
        return "not_listed"
    if evidence == {True}:
        return "enabled"
    if evidence == {False}:
        return "disabled"
    return "unknown"


def _account(
    variants: dict[int | None, str], flags: dict[str, set[bool | None]] | None,
) -> dict[str, Any]:
    if not variants:
        return {"status": "not_applicable"}
    if flags is None:
        return {"status": "unknown"}
    groups: dict[str, list[int]] = {}
    for seconds, key in variants.items():
        status = catalog_status(flags.get(key))
        if seconds is None:
            return {"status": status}
        groups.setdefault(status, []).append(seconds)
    if len(groups) == 1:
        return {"status": next(iter(groups))}
    return {"status": "mixed", "seconds_by_status": groups}


def lite_duration_conflict(item: ModelVariant) -> bool:
    """A catalog duration is evidence about the key, never a request selector."""
    return item.kind == "video" and item.key in LITE_KEYS and item.duration_seconds not in (None, 8)


def _catalog_flags(
    models: Sequence[ModelVariant] | None, family: str,
) -> dict[str, set[bool | None]] | None:
    if models is None:
        return None
    flags: dict[str, set[bool | None]] = {}
    for item in models:
        if item.kind == family:
            flags.setdefault(item.key, set()).add(None if lite_duration_conflict(item) and item.enabled else item.enabled)
    return flags


def _implementation(mode: str, variants: dict[int | None, str]) -> dict[str, Any]:
    result: dict[str, Any] = {"supported": bool(variants)}
    if variants:
        ratios = IMAGE_ASPECT_RATIOS if mode == "IMAGE" else VIDEO_ASPECT_RATIOS
        result["aspect_ratios"] = [r for r in ratios if ":" in r]
    if variants and mode != "IMAGE":
        result["resolution_inputs"] = ["360p", "720p"] if any(k.startswith("macaron_cookie_") for k in variants.values()) else ["720p"]
        result["max_references"] = MAX_REFERENCES if mode in ("REFERENCES", "EDIT_VIDEO", "EXTEND_VIDEO") else 0
    if variants and mode == "IMAGE":
        result.update(native_resolution_selector=False, style_preset_selector=False)
        if variants.get(None) == "BELUGA_THINKING_MED":
            result["max_references"] = MAX_NB3_REFERENCES
    elif variants and mode == "EDIT_VIDEO":
        result["edit_window_seconds"] = [MIN_EDIT_VIDEO_SECONDS, MAX_EDIT_VIDEO_SECONDS]
    elif variants and mode != "IMAGE":
        result["seconds"] = list(variants)
    return result


def capabilities(
    kind: Literal["image", "video"] | None = None, *, models: Sequence[ModelVariant] | None = None,
) -> dict[str, Any]:
    """Report documented and implemented modes plus optional catalog evidence.

    Supply a fresh list_models() result for account evidence. None means offline.
    Family availability never implies verified access or a successful render.
    """
    if kind not in (None, "image", "video"):
        raise ValidationError("kind must be image or video.")
    rows = []
    for family, aliases in ALIASES.items():
        modes = ("IMAGE",) if family == "image" else _MODES
        if kind and kind != family:
            continue
        flags = _catalog_flags(models, family)
        keys = set(flags) if flags is not None else None
        for alias in aliases:
            for mode in modes:
                variants = _variants(alias, mode, keys)
                implemented = _implementation(mode, variants)
                if alias == "omni" and mode in {"TEXT", "START_FRAME", "REFERENCES", "EDIT_VIDEO"}:
                    implemented["max_seconds_by_plan"] = {"free": 10, "paid": 15, "unknown": 10}
                rows.append({
                    "kind": family, "model": alias, "mode": mode,
                    "documented": documented_mode(alias, mode), "implemented": implemented,
                    "account": _account(variants, flags), "live_verified": None,
                })
    return {
        "documentation": dict(DOCUMENTATION),
        "catalog_loaded": models is not None,
        "scope": "Generation aliases at 16:9, video at 720p. Account status is the catalog family flag only.",
        "max_generation_count": MAX_COUNT, "max_video_references": MAX_REFERENCES,
        "capabilities": rows, "submits_nothing": True,
    }


async def capabilities_with_client(client: Any, kind: Literal["image", "video"] | None = None) -> dict[str, Any]:
    """Read the catalog once per request. Propagate stop signals and never reuse stale flags."""
    report = capabilities(kind, models=await client.list_models())
    report["catalog_read_at"] = datetime.now(timezone.utc).isoformat()
    return report
