"""Optional estimated-credit ceiling scoped to one durable batch."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ._budget import resolve_max_credits
from .preflight import preflight_steps
from .exceptions import CreditCapExceededError, ValidationError
from ._batch import Row

if TYPE_CHECKING:
    from ._batch_engine import Driver


def configure(record: Row, cap: int | None, *, new: bool) -> None:
    if cap is None:
        return
    if type(cap) is not int or cap < 0:
        raise ValidationError("max_credits must be a non-negative integer.")
    if not new:
        if record.get("budget", {}).get("max_credits") != cap:
            raise ValidationError("The batch budget is immutable. Check flow_batch_status.")
        return
    record["budget"] = {"max_credits": cap, "estimated_committed": 0, "entries": []}


def check_pending_edits(record: Row) -> None:
    """A known unpriceable tail must not consume an earlier step's budget."""
    remaining = [r for r in record["steps"] if r["status"] != "completed"]
    if not remaining or remaining[0]["status"] != "pending":
        return  # Recovery and reconciliation never start a new submission.
    if any(r["op"] == "edit_video" for r in remaining):
        if "budget" in record or resolve_max_credits() is not None:
            raise CreditCapExceededError("Cannot verify video edit costs under a credit budget.",
                                         details={"reason": "price_unknown"})


async def reserve(driver: Driver, record: Row, row: Row, steps: list[Row], index: int) -> int:
    """Quote only the next dispatch. Persist with submitting before any mutation."""
    limits = _limits(record) if "budget" in record else None
    with driver.guard(row["count"]):
        client = await driver.client()
        models = await client.list_models()
        credits = await client.get_credits()
    keys: dict[str, set[str]] = {}
    for model in models:
        keys.setdefault(model.kind, set()).add(model.key)
    quote = preflight_steps(steps, models=models, valid_keys=keys, service_tier=credits.service_tier,
                            paygate_tier=getattr(credits, "paygate_tier", None),
                            check_local_files=False)["steps"][index]
    if not quote["ok"]:
        raise ValidationError("Invalid operation for current catalog.", details={"step": quote})
    if quote["count"] != row["count"]:
        raise ValidationError("Batch output count differs from its quote. Check the manifest.")
    model_key, estimate = quote["model_key"], quote["estimated_credits"]
    if limits is None:
        # A pinned shot can also run without an aggregate batch budget.
        cap = resolve_max_credits()
        if estimate is None or (cap is not None and estimate > cap):
            raise CreditCapExceededError("Cannot fit the approved shot within the per-call cap.")
        return estimate
    return reserve_estimate(record, row, model_key, estimate, limits=limits)


def _limits(record: Row) -> tuple[int, int | None]:
    budget = record["budget"]
    per_call = resolve_max_credits()
    remaining = budget["max_credits"] - budget["estimated_committed"]
    return remaining, per_call


def reserve_estimate(record: Row, row: Row, model_key: str, estimate: int | None,
                     *, limits: tuple[int, int | None] | None = None) -> int:
    """Apply the same cumulative and per-call caps to either source of prices."""
    budget = record["budget"]
    remaining, per_call = limits or _limits(record)
    ceiling = remaining if per_call is None else min(per_call, remaining)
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
