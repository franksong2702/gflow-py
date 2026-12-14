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


async def reserve(driver: Driver, record: Row, row: Row, steps: list[Row], index: int) -> int:
    """Quote only the next dispatch. Persist with submitting before any mutation."""
    budget = record["budget"]
    per_call = resolve_max_credits()
    remaining = budget["max_credits"] - budget["estimated_committed"]
    ceiling = remaining if per_call is None else min(per_call, remaining)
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
