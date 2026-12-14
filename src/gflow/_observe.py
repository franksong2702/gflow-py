"""Best-effort instrumentation shared by generation entry points."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from contextvars import ContextVar
from functools import wraps
from types import CoroutineType
from typing import Any, ParamSpec, TypeVar

from . import _stats
from ._write_history import IMAGE_UPLOADS
from ._mcp_pause import check_profile, persist_risk
from ._budget import estimate_credits_from_catalog
from ._proto.models import IMAGE_MODEL_ALIASES, OMNI_VIDEO_ALIASES
from .exceptions import (
    AuthError,
    CreditCapExceededError,
    ProfileLockedError,
    QuotaExceededError,
    RateLimitedError,
    RiskChallengedError,
    ValidationError,
)
from .types import MediaItem

P = ParamSpec("P")
T = TypeVar("T")
Row = dict[str, Any]
_active: ContextVar[Row | None] = ContextVar("gflow_attempt", default=None)
quote_checked: ContextVar[bool | None] = ContextVar("gflow_quote_checked", default=None)


def guarded_write(profile: str | None, kind: str, *, upload_image: bool = False) -> None:
    if upload_image:
        _stats.event(profile, IMAGE_UPLOADS[kind])
        return  # An upload inside a generation never owns its outcome or quote.
    at = _stats.event(profile, kind)
    row = _active.get()
    # Ignore uploads before dispatch. Only the last dispatch owns the outcome.
    if row is not None and row.get("submitted") is not None and row.get("profile") == profile:
        row.update(guarded_at=at, quote_checked=quote_checked.get())


_MODELS = {
    *IMAGE_MODEL_ALIASES,
    *OMNI_VIDEO_ALIASES,
    "fast",
    "quality",
    "default",
    "relaxed",
    "fast-relaxed",
}
_ERRORS = {
    AuthError: "auth",
    CreditCapExceededError: "budget",
    ProfileLockedError: "profile_busy",
    QuotaExceededError: "quota",
    RateLimitedError: "rate_limit",
    RiskChallengedError: "risk",
    ValidationError: "validation",
    asyncio.CancelledError: "cancelled",
    TimeoutError: "timeout",
}


def quote(
    key: str, models: Any, tier: int | None, count: int, unit: int | None
) -> None:
    with suppress(Exception):
        row = _active.get()
        if row is not None:
            row["estimate"] = (
                unit * count
                if unit is not None
                else estimate_credits_from_catalog(
                    models or [], key, service_tier=tier, count=count
                )
            )


def dispatch() -> None:
    with suppress(Exception):
        row = _active.get()
        if row is not None:
            row["submitted"] = time.time()


def _params(op: str, args: Row) -> Row:
    model = args.get("model", op).strip().lower()
    aspect = args.get("aspect_ratio")
    resolution = args.get("resolution") or args.get("scale") or args.get("target")
    seconds = args.get("duration_seconds")
    if seconds is None and op == "generate_video":
        from ._model_policy import generation_seconds
        seconds = generation_seconds(model)
    return dict(
        started=time.time(),
        operation=op,
        model=model if model in _MODELS or model == op else "custom",
        count=int(args.get("count", 1)),
        aspect=aspect if aspect in {"16:9", "9:16", "1:1", "4:3", "3:4"} else None,
        resolution=resolution
        if resolution in {"360p", "720p", "1080p", "2k", "4k"}
        else None,
        seconds=seconds if type(seconds) is int else None,
        refs=len(args.get("references") or []),
        estimate=0 if op == "decompose_image_layers" else None,
        submitted=None,
    )


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _updates(
    result: Any, error: BaseException | None, workflow: bool
) -> dict[str, str]:
    states = {}
    details = getattr(error, "details", {})
    for status in ("completed", "failed"):
        for mid in details.get(status + "_media_ids", []):
            states[_hash(mid)] = status
    for item in result or []:
        if isinstance(item, MediaItem):
            mid = (item.workflow_id or item.id) if workflow else item.id
            states[_hash(mid)] = (
                "failed"
                if item.status == "failed"
                else "completed"
                if item.download_url
                else "running"
            )
    return states


def _finish(
    profile: str,
    row: Row,
    result: Any,
    error: BaseException | None,
    poll: bool,
    workflow: bool,
) -> None:
    reason = _ERRORS.get(type(error), "upstream") if error else None
    states = _updates(result, error, workflow)
    if poll:
        if reason:
            _stats.event(profile, reason)
        _stats.settle(
            profile, {h: s for h, s in states.items() if s != "running"}, reason
        )
        return
    outcome = "completed" if result else "uncertain"
    if error:
        outcome = (
            "rejected"
            if row["submitted"] is None or getattr(error, "charged", None) == "no"
            else "uncertain"
        )
    for h in row.pop("pending", []):
        states.setdefault(h, "running")
    row.update(
        reason=reason,
        outcome=outcome,
        elapsed_ms=max(0, int((time.time() - row["started"]) * 1000)),
    )
    row.pop("profile", None)
    _stats.record(profile, row, states)


def observe(fn: Callable[P, Awaitable[T]]) -> Callable[P, CoroutineType[Any, Any, T]]:
    sig = inspect.signature(fn)
    op = fn.__name__
    poll = op.startswith("poll_")

    async def observed(*args: P.args, **kwargs: P.kwargs) -> T:
        context = None
        with suppress(Exception):
            client = args[0]
            profile = getattr(client, "_profile", None)
            if _stats.enabled() and isinstance(profile, str) and profile:
                bound = sig.bind(*args, **kwargs)
                bound.apply_defaults()
                params = bound.arguments
                active = _active.get()
                if poll and active is not None:
                    active["pending"] = [
                        _hash(mid)
                        for mid in params.get(
                            "media_ids", params.get("workflow_ids", [])
                        )
                    ]
                else:
                    workflow = op == "poll_image_status" or bool(
                        params.get("async_mode")
                    )
                    row = {} if poll else _params(op, params)
                    row["profile"] = profile
                    source = getattr(client, "_stats_source", "sdk")
                    row["source"] = source if source in {"cli", "mcp"} else "sdk"
                    context = (profile, row, poll, workflow)
        if context is None:
            return await fn(*args, **kwargs)
        return await _capture(fn(*args, **kwargs), *context)

    @wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
        # Account safety must not depend on the best-effort stats path.
        client = args[0] if args else kwargs.get("self")
        profile = getattr(client, "_profile", None)
        direct = getattr(client, "_stats_source", None) == "sdk"
        if direct and isinstance(profile, str) and not poll:
            check_profile(profile)
        try:
            return await observed(*args, **kwargs)
        except RiskChallengedError as exc:
            if direct and isinstance(profile, str):
                persist_risk(profile, exc)
            raise

    return wrapper


async def _capture(
    call: Awaitable[T], profile: str, row: Row, poll: bool, workflow: bool
) -> T:
    token = _active.set(None if poll else row)
    result = error = None
    try:
        result = await call
        return result
    except BaseException as exc:
        error = exc
        raise
    finally:
        _active.reset(token)
        with suppress(Exception):
            await asyncio.to_thread(
                _finish, profile, row, result, error, poll, workflow
            )


def balance(profile: str | None, raw: Any) -> None:
    # parse_credits defaults malformed totals to zero. That's not a real sample.
    with suppress(Exception):
        if isinstance(raw, list) and raw and type(raw[0]) is int and raw[0] >= 0:
            _stats.event(profile, "balance", raw[0])
