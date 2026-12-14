"""Account identity, credits, model catalog and credit-budget checks."""

from __future__ import annotations

import time

from .._observe import quote, balance
from ..capabilities import catalog_status, lite_duration_conflict
from .._budget import (
    enforce_credit_cap,
    estimate_credits_from_catalog,
    resolve_max_credits,
)
from .._proto import (
    RPC_CREDITS,
    RPC_MODELS,
    RPC_WHOAMI,
    parse_credits,
    parse_models,
    parse_user_account,
)

from ..exceptions import (
    AuthError, QuotaExceededError, RateLimitedError, RiskChallengedError, RpcError, ValidationError,
)
from ..types import (
    AccountCredits,
    ModelVariant,
    UserAccount,
)


from ._base import ClientBase


_CATALOG_TTL = 300.0


def _dispatch_models(models: list[ModelVariant] | None, kind: str, key: str) -> list[ModelVariant]:
    matches = [m for m in models or [] if m.kind == kind and m.key == key]
    status = catalog_status({m.enabled for m in matches})
    if status in ("not_listed", "disabled"):
        raise ValidationError(
            f"Cannot submit {kind} model {key!r} (catalog status {status}). "
            "Check account capabilities for this mode and duration before choosing a model.",
            details={"model_key": key, "kind": kind, "catalog_status": status},
        )
    if any(lite_duration_conflict(m) for m in matches):
        raise ValidationError("Catalog duration conflicts with the 8s Lite request.")
    return matches


class _AccountMixin(ClientBase):
    _catalog_expires: float | None = None
    # ── Account & Model Catalog ──────────────────────────────────────────────

    async def whoami(self) -> UserAccount:
        payload = [["me"], [[["person.photo", "person.name", "person.email", "person.metadata"]], None, [1, 7, 10]]]
        raw = await self._rpc.call(RPC_WHOAMI, payload)
        return parse_user_account(raw)

    async def get_credits(self) -> AccountCredits:
        # A failed refresh must not leave a previously paid plan authorized.
        self._cached_service_tier = None
        self._cached_paygate_tier = None
        raw = await self._rpc.call(RPC_CREDITS, [])
        credits = parse_credits(raw)
        self._cached_service_tier = credits.service_tier
        self._cached_paygate_tier = credits.paygate_tier
        balance(getattr(self, "_profile", None), raw)
        return credits

    async def list_models(self, kind: str | None = None) -> list[ModelVariant]:
        # A failed explicit refresh must not authorize a later call from stale data.
        self._catalog_expires = 0.0
        if self._cached_models is not None:
            self._cached_service_tier = None
            self._cached_paygate_tier = None
        raw = await self._rpc.call(RPC_MODELS, [])
        models = parse_models(raw)
        by_kind: dict[str, set[str]] = {}
        for m in models:
            by_kind.setdefault(m.kind, set()).add(m.key)
        self._cached_model_keys = by_kind
        self._cached_models = list(models)
        self._catalog_expires = time.monotonic() + _CATALOG_TTL
        if kind:
            low = kind.strip().lower()
            models = [m for m in models if m.kind == low]
        return models

    async def _get_valid_model_keys(self, kind: str) -> set[str] | None:
        if self._cached_model_keys is None or (
            self._catalog_expires is not None and time.monotonic() >= self._catalog_expires
        ):
            try:
                await self.list_models()
            except RpcError as exc:
                # Only the read failed. No render needs reconciliation.
                raise RpcError("Cannot verify the model catalog. Refresh it before submitting.",
                               rpc_id=RPC_MODELS, charged="no", next_action="retry") from exc
        return (self._cached_model_keys or {}).get(kind)

    async def _video_tier(self) -> int | None:
        if self._cached_service_tier is None:
            try:
                await self.get_credits()
            except RpcError as exc:
                raise RpcError("Cannot verify the video plan.", rpc_id=RPC_CREDITS, charged="no") from exc
        return self._cached_service_tier

    async def _enforce_credit_budget(
        self,
        model_key: str,
        *,
        count: int = 1,
        max_credits: int | None = None,
        known_unit_cost: int | None = None,
        duration_pricing: bool = False,
        kind: str | None = None,
    ) -> None:
        """Abort before launching browser / minting tokens if estimated spend exceeds max_credits."""
        matches = _dispatch_models(self._cached_models, kind, model_key) if kind else None
        if duration_pricing:
            # Even a zero scalar can have a nonzero overage. Never publish it as a total.
            quote(model_key, [], self._cached_service_tier, count, None)
            enforce_credit_cap(estimated_credits=None, max_credits=resolve_max_credits(max_credits),
                               model_key=model_key, count=count, service_tier=self._cached_service_tier)
            return
        quote(model_key, matches if matches is not None else self._cached_models, self._cached_service_tier, count, known_unit_cost)
        cap = resolve_max_credits(max_credits)
        if cap is None:
            return
        if known_unit_cost is not None:
            enforce_credit_cap(
                estimated_credits=known_unit_cost * max(1, int(count)),
                max_credits=cap,
                model_key=model_key,
                count=count,
                service_tier=self._cached_service_tier,
            )
            return
        if self._cached_models is None:
            try:
                await self.list_models()
            except (AuthError, QuotaExceededError, RateLimitedError, RiskChallengedError):
                raise
            except Exception:
                pass  # fall through: enforce_credit_cap fails closed on an unknown price
        if self._cached_service_tier is None:
            try:
                await self.get_credits()
            except (AuthError, QuotaExceededError, RateLimitedError, RiskChallengedError):
                raise
            except Exception:
                pass
        quote(model_key, matches if matches is not None else self._cached_models, self._cached_service_tier, count, known_unit_cost)
        estimated = estimate_credits_from_catalog(
            matches if matches is not None else self._cached_models or [],
            model_key,
            service_tier=self._cached_service_tier,
            count=count,
        )
        enforce_credit_cap(
            estimated_credits=estimated,
            max_credits=cap,
            model_key=model_key,
            count=count,
            service_tier=self._cached_service_tier,
        )
