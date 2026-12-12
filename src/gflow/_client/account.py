"""Account identity, credits, model catalog and credit-budget checks."""

from __future__ import annotations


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
    AuthError, QuotaExceededError, RateLimitedError, RiskChallengedError,
)
from ..types import (
    AccountCredits,
    ModelVariant,
    UserAccount,
)


from ._base import ClientBase


class _AccountMixin(ClientBase):
    # ── Account & Model Catalog ──────────────────────────────────────────────

    async def whoami(self) -> UserAccount:
        payload = [["me"], [[["person.photo", "person.name", "person.email", "person.metadata"]], None, [1, 7, 10]]]
        raw = await self._rpc.call(RPC_WHOAMI, payload)
        return parse_user_account(raw)

    async def get_credits(self) -> AccountCredits:
        raw = await self._rpc.call(RPC_CREDITS, [])
        credits = parse_credits(raw)
        if credits.service_tier is not None:
            self._cached_service_tier = credits.service_tier
        return credits

    async def list_models(self, kind: str | None = None) -> list[ModelVariant]:
        raw = await self._rpc.call(RPC_MODELS, [])
        models = parse_models(raw)
        by_kind: dict[str, set[str]] = {}
        for m in models:
            by_kind.setdefault(m.kind, set()).add(m.key)
        self._cached_model_keys = by_kind
        self._cached_models = models
        if kind:
            low = kind.strip().lower()
            models = [m for m in models if m.kind == low]
        return models

    async def _get_valid_model_keys(self, kind: str) -> set[str] | None:
        if self._cached_model_keys is None:
            try:
                await self.list_models()
            except (AuthError, QuotaExceededError, RateLimitedError, RiskChallengedError):
                raise
            except Exception:
                return None
        if self._cached_model_keys is None:
            return None
        return self._cached_model_keys.get(kind)

    async def _enforce_credit_budget(
        self,
        model_key: str,
        *,
        count: int = 1,
        max_credits: int | None = None,
        known_unit_cost: int | None = None,
    ) -> None:
        """Abort before launching browser / minting tokens if estimated spend exceeds max_credits."""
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
        estimated = estimate_credits_from_catalog(
            self._cached_models or [],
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
