"""Shared base for the ``FlowClient`` mixins: instance attributes and cross-mixin stubs."""

from __future__ import annotations

from .._polling import DEFAULT_POLL_INTERVAL

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager

from ..exceptions import GFlowError
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from .._recaptcha import RecaptchaTokenProvider
from .._rpc import FlowHttpRpc
from ..types import (
    MediaItem,
    ModelVariant,
    ProjectContents,
)


MAX_VIDEO_UPLOAD_BYTES = 100 * 1024 * 1024  # 100 MiB exact Google Flow upstream video cap (`104,857,600` bytes)
ALLOWED_VIDEO_MIMES = frozenset(
    {
        "video/mp4",
        "video/quicktime",
        "video/webm",
        "video/x-m4v",
        "video/3gpp",
        "video/x-msvideo",
    }
)
from .._validate import MAX_EDIT_VIDEO_SECONDS, MIN_EDIT_VIDEO_SECONDS  # noqa: F401  (re-exported)



@contextmanager
def submitted_wait(ids: list[str], *, workflow: bool = False) -> Iterator[None]:
    """A rejected poll cannot establish the cost of the preceding submission."""
    try:
        yield
    except GFlowError as exc:
        exc.details["workflow_ids" if workflow else "media_ids"] = list(ids)
        if exc.charged != "yes":
            exc.charged = "maybe"
        exc.retriable = False
        exc.next_action = "reconcile"
        raise


class ClientBase:
    """Declares the state every mixin uses. ``FlowClient.__init__`` assigns it.

    The ``TYPE_CHECKING`` block repeats the signatures of methods one mixin calls on
    another, so type checkers can see them; at runtime the real methods come from the
    mixins via the MRO.
    """

    _rpc: FlowHttpRpc
    _storage_state_path: Path
    _profile: str
    _recaptcha: RecaptchaTokenProvider
    _recovery_lock: asyncio.Lock
    _scene_meta_cache: dict[str, tuple[str, str]]
    _cached_model_keys: dict[str, set[str]] | None
    _cached_models: list[ModelVariant] | None
    _cached_service_tier: int | None
    _cached_paygate_tier: int | None

    if TYPE_CHECKING:
        async def _recover_session(self) -> httpx.Cookies:
            ...

        async def poll_media(
            self,
            media_ids: list[str],
            *,
            wait: bool = False,
            poll_interval: float = DEFAULT_POLL_INTERVAL,
            timeout: float = 600.0,
        ) -> list[MediaItem]:
            ...

        async def resolve_project_id(self, project_id_or_prefix: str | None = None) -> str:
            ...

        async def _call_guarded(
            self,
            action: str,
            project_id: str,
            build_fn: Any,
        ) -> Any:
            ...

        async def _video_tier(self) -> int | None:
            ...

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
            ...

        async def _ensure_media_id(self, project_id: str, ref_or_path: str | Path) -> str:
            ...

        async def _get_valid_model_keys(self, kind: str) -> set[str] | None:
            ...

        async def get_media(self, media_id: str) -> MediaItem:
            ...

        async def _ensure_video_media_id(self, project_id: str, ref_or_path: str | Path) -> str:
            ...

        async def upload_video(
            self,
            project_id: str | None,
            source: str | Path | bytes,
            *,
            file_name: str | None = None,
            mime_type: str | None = None,
            trim_start_seconds: float | None = None,
            trim_end_seconds: float | None = None,
            wait: bool = True,
            poll_interval: float = DEFAULT_POLL_INTERVAL,
            timeout: float = 120.0,
        ) -> MediaItem:
            ...

        async def get_project_contents(self, project_id: str | None = None) -> ProjectContents:
            ...
