"""Optional estimated-credit ceiling scoped to one durable batch."""

from __future__ import annotations

from .._budget import estimate_credits_from_catalog, resolve_max_credits
from ..exceptions import CreditCapExceededError, ValidationError
from ._batch import Row
from ._toolctx import ToolContext


def configure(record: Row, cap: int | None, *, new: bool) -> None:
    if cap is None:
        return
    if not new:
        if record.get("budget", {}).get("max_credits") != cap:
            raise ValidationError("The batch budget is immutable. Check flow_batch_status.")
        return
    if type(cap) is not int or cap < 0:
        raise ValidationError("max_credits must be a non-negative integer.")
    record["budget"] = {"max_credits": cap, "estimated_committed": 0, "entries": []}


async def reserve(ctx: ToolContext, record: Row, row: Row, model_key: str) -> int:
    """Quote only the next dispatch. Save with 'submitting' before any mutation."""
    budget = record["budget"]
    per_call = resolve_max_credits()
    remaining = budget["max_credits"] - budget["estimated_committed"]
    ceiling = remaining if per_call is None else min(per_call, remaining)
    with ctx.scheduler.mutation(render_count=row["count"]):
        client = await ctx.manager.get()
        models = await client.list_models()
        tier = (await client.get_credits()).service_tier
    estimate = estimate_credits_from_catalog(models, model_key, service_tier=tier, count=row["count"])
    details = dict(remaining=remaining, per_call=per_call, model_key=model_key, estimated_credits=estimate)
    if estimate is None or estimate < 0:
        raise CreditCapExceededError("Unknown price under batch budget. Check the catalog.", details=details)
    if estimate > ceiling:
        raise CreditCapExceededError("Estimate exceeds remaining batch or per-call budget.", details=details)
    budget["entries"].append(dict(
        step_id=row["step_id"], revision=record["revision"], attempt=row.get("attempt", 0),
        model_key=model_key, count=row["count"], estimated_credits=estimate,
    ))
    budget["estimated_committed"] += estimate
    return estimate


def release_unsubmitted(record: Row) -> None:
    # At most one active advance per batch. Only a proven no-charge rejection
    # without a durable job can remove its own reservation.
    if budget := record.get("budget"):
        budget["estimated_committed"] -= budget["entries"].pop()["estimated_credits"]
