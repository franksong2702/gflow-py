"""Pre-flight credit budget guard for Google Flow generation operations."""

from __future__ import annotations

import os
from collections.abc import Sequence

from .exceptions import CreditCapExceededError, ValidationError
from .types import ModelVariant

MAX_CREDITS_ENV = "GFLOW_MAX_CREDITS"


def resolve_max_credits(explicit: int | None = None) -> int | None:
    """Resolve the effective per-call credit ceiling from explicit arg or ``GFLOW_MAX_CREDITS``."""
    if explicit is not None:
        val = int(explicit)
        if val < 0:
            raise ValidationError(f"max_credits must be >= 0 (got {val}).")
        return val
    raw = (os.environ.get(MAX_CREDITS_ENV) or "").strip()
    if not raw:
        return None
    try:
        val = int(raw)
    except ValueError as exc:
        raise ValidationError(
            f"Invalid {MAX_CREDITS_ENV}={raw!r}: must be a non-negative integer."
        ) from exc
    if val < 0:
        raise ValidationError(f"Invalid {MAX_CREDITS_ENV}={val}: must be >= 0.")
    return val


def duration_priced(key: str, mode: str | None = None) -> bool:
    """The scalar catalog field carries no verified time unit or rate breakpoints."""
    return mode in {"EDIT_VIDEO", "UPSAMPLE_VIDEO"} or key.lower().startswith(
        ("macaron_cookie_edit", "abra_edit", "veo_3_1_upsampler_", "omni_upsampler_")
    )


def estimate_credits_from_catalog(
    models: Sequence[ModelVariant],
    model_key: str,
    *,
    service_tier: int | None = None,
    count: int = 1,
) -> int | None:
    """Estimate total credit cost for ``model_key`` x ``count`` using Flow's ``HTrJv`` catalog.

    When the caller's ``service_tier`` is known and present in ``credits_by_tier``, uses
    that exact tier quote; otherwise conservatively falls back to the highest quoted tier
    cost so budget enforcement errs on the side of protecting user credits.
    """
    if duration_priced(model_key):
        return None
    # Repeated keys must not make a cap depend on the catalog's ordering.
    prices: list[int] = []
    for variant in models:
        if variant.key != model_key:
            continue
        quotes = variant.credits_by_tier
        if not quotes or any(price < 0 for price in quotes.values()):
            return None
        prices.append(quotes[service_tier] if service_tier is not None and service_tier in quotes else max(quotes.values()))
    return max(prices) * max(1, int(count)) if prices else None


def enforce_credit_cap(
    *,
    estimated_credits: int | None,
    max_credits: int | None,
    model_key: str,
    count: int = 1,
    service_tier: int | None = None,
) -> None:
    """Raise :class:`CreditCapExceededError` before submitting if estimated spend exceeds ``max_credits``.

    Fails closed: when a budget is set but the cost cannot be estimated (catalog unavailable,
    unknown model key, or no per-tier quote), the submit is refused rather than silently allowed.
    """
    if max_credits is None:
        return
    if estimated_credits is None:
        raise CreditCapExceededError(
            f"Refusing to submit {model_key} (count={count}): max_credits={max_credits} is set but the "
            "credit cost could not be verified from Flow's model catalog. Keep the budget in place and verify pricing.",
            details={
                "model_key": model_key,
                "count": max(1, int(count)),
                "estimated_credits": None,
                "max_credits": max_credits,
                "service_tier": service_tier,
                "reason": "price_unknown",
            },
        )
    if estimated_credits > max_credits:
        raise CreditCapExceededError(
            f"Refusing to submit {model_key} (count={count}): estimated cost is {estimated_credits} credits, "
            f"which exceeds max_credits={max_credits}. Raise max_credits or pick a cheaper model.",
            details={
                "model_key": model_key,
                "count": max(1, int(count)),
                "estimated_credits": estimated_credits,
                "max_credits": max_credits,
                "service_tier": service_tier,
            },
        )
