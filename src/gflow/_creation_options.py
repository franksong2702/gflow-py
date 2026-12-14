"""Describe a fixed input shape and compare one model substitution at a time."""
from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from ._proto.models import video_generation_mode
from .capabilities import documented_mode
from .exceptions import ValidationError

if TYPE_CHECKING:
    from .preflight import StepReport


def input_mode(op: str | None, step: Mapping[str, Any], refs: int) -> str | None:
    if op == "generate_image":
        return "IMAGE"
    if op != "generate_video":
        return "EDIT_VIDEO" if op in ("edit", "edit_video") else "EXTEND_VIDEO"
    try:
        return video_generation_mode(start=bool(step.get("start_frame")),
                                     end=bool(step.get("end_frame")), references=refs > 0)
    except ValidationError:
        return None  # Keep the actual validator error on each candidate.


def describe(alias: str, row: StepReport, step: Mapping[str, Any]) -> dict[str, Any]:
    """Keep the requested mode visible even when the SDK cannot encode it."""
    refs = step.get("refs", step.get("references")) or []
    n = len(refs) if isinstance(refs, list) else 1
    mode = row.mode or input_mode(row.op, step, n)
    doc = documented_mode(alias, mode) if mode else {}
    seconds = row.duration_seconds if row.duration_seconds is not None else step.get("duration")
    unit = None if row.estimated_credits is None else row.estimated_credits // row.count
    controls: dict[str, Any] = {}
    if mode == "IMAGE":
        controls["native_resolution_selector"] = False
        requested = step.get("native_resolution") or step.get("resolution")
        if isinstance(requested, str) and requested.strip().upper() in ("1K", "2K"):
            controls["requested_native_resolution"] = requested.strip().upper()
    if alias == "lite" and mode in {"TEXT", "START_FRAME", "START_END_FRAMES", "REFERENCES"}:
        controls["client_seconds"] = [8]
    return dict(
        **controls, provider="flow", model=alias, model_key=row.model_key, mode=mode,
        aspect_ratio=step.get("aspect") or step.get("aspect_ratio") or ("source" if mode == "EDIT_VIDEO" else "16:9"),
        resolution=None if mode == "IMAGE" else step.get("resolution") or "720p",
        duration_seconds=seconds if row.op in ("generate_video", "extend", "extend_video") else None,
        reference_count=n, base_image=bool(step.get("base_image")), count=row.count,
        documented=doc, catalog_status=row.catalog_status, cost_basis=row.cost_basis,
        credits_per_output=unit, estimated_credits=row.estimated_credits,
        extension_eligibility=row.extension_eligibility,
        requires_paid_plan=row.requires_paid_plan, compatible=row.ok, quotable=row.quote_id is not None,
        errors=row.errors, warnings=row.warnings,
    )


def _action(option: dict[str, Any], loaded: bool) -> str:
    if not option["compatible"]:
        return "review_exclusion"
    if not loaded:
        return "check_account"
    if not option["quotable"]:
        return "verify_access_or_price"
    if option["plan_budget_status"] == "over_budget":
        return "reduce_cost"
    if option["plan_budget_status"] == "unverifiable":
        return "check_plan"
    return "preflight_choice"


def compare(reports: list[StepReport], loaded: bool, cap: int | None) -> None:
    """Rank exact prices for this shape, keeping alias order and the requested choice intact."""
    def confirmed(row: StepReport) -> bool:
        return row.ok and (row.cost_basis == "no_generation" or row.quote_id is not None)

    blockers = sum(not confirmed(r) for r in reports)
    subtotal = sum(r.estimated_credits or 0 for r in reports if confirmed(r))
    for row in reports:
        costs = sorted({o["estimated_credits"] for o in row.options if o["quotable"]})
        others_known = blockers == int(not confirmed(row))
        others = subtotal - ((row.estimated_credits or 0) if confirmed(row) else 0)
        for o in row.options:
            if o["model_key"]:
                o["same_key_as"] = [other["model"] for other in row.options
                                    if other is not o and other["model_key"] == o["model_key"]]
            price = o["estimated_credits"]
            o["price_rank"] = costs.index(price) + 1 if o["quotable"] else None
            known = others + (price if o["quotable"] else 0)
            complete = others_known and o["quotable"]
            o["plan_estimated_credits"] = known if complete else None
            o["plan_budget_status"] = _budget(known, complete, cap)
            o["next_action"] = _action(o, loaded)


def _budget(known: int, complete: bool, cap: int | None) -> str:
    if cap is not None and known > cap:
        return "over_budget"
    if not complete:
        return "unverifiable"
    return "not_set" if cap is None else "within_budget"
