"""FastMCP server and production-hardened tool definitions for Google Flow (`gflow-mcp`)."""

from __future__ import annotations

import asyncio
from .._polling import poll_delays
import base64
import binascii
from datetime import datetime, timezone
import functools
import hashlib
import inspect
import json
import random
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, nullcontext
from ._singleton import server_lease
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.auth import AuthProvider

from .._creation_quote import verify_quote
from .._mcp_pause import check_profile, persist_risk, risk_scope
from .._session_policy import auto_recover_enabled, keepalive_enabled
from .._stats import event
from ..auth import (
    DEFAULT_KEEPALIVE_INTERVAL_SECONDS,
    _session_version,
    get_auth_expired_cooldown_remaining,
    get_rotation_cooldown_remaining,
)
from ..client import (
    ALLOWED_VIDEO_MIMES,
    MAX_VIDEO_UPLOAD_BYTES,
    FlowClient,
)
from ..exceptions import AuthError, ERR_UPSTREAM_ERROR, GFlowError, ValidationError
from ..media_probe import detect_video_mime
from ..paths import get_active_profile, get_storage_state_path, load_context
from ..types import MediaItem
from ._filelink import FileTransferConfig
from ._jobs import JobStore
from ._ratelimit import GenerationRateLimiter
from ._scheduler import GenerationScheduler
from ._toolctx import ToolContext
from ._pathguard import resolve_confined_output

__all__ = [
    "MAX_INLINE_IMAGE_BYTES",
    "MAX_INLINE_VIDEO_BYTES",
    "SERVER_INSTRUCTIONS",
    "SERVER_NAME",
    "create_server",
]

SERVER_NAME = "gflow"
MAX_INLINE_IMAGE_BYTES = 15 * 1024 * 1024  # 15 MiB decoded bytes for inline JSON-RPC base64
MAX_URL_FETCH_IMAGE_BYTES = 20 * 1024 * 1024  # 20 MiB (`20,971,520` bytes) exact Google Flow image cap
MAX_INLINE_VIDEO_BYTES = 15 * 1024 * 1024  # 15 MiB decoded bytes for inline JSON-RPC video base64
MAX_URL_FETCH_VIDEO_BYTES = MAX_VIDEO_UPLOAD_BYTES  # 100 MiB (`104,857,600` bytes) exact Google Flow video cap
DEFAULT_SOFT_WAIT_SECONDS = 25.0
MAX_SOFT_WAIT_SECONDS = 35.0
GENERATION_RESPONSE_BUDGET_SECONDS = 50.0  # Leave headroom for 60s connectors.

_FILE_PATH_DISABLED = (
    "file_path is disabled on the remote HTTP transport; use image_base64 or flow_create_upload_link."
)
_VIDEO_FILE_PATH_DISABLED = (
    "file_path is disabled on the remote HTTP transport; use video_base64, video_url, or flow_create_upload_link(kind='video')."
)
_PROFILE_SWITCH_DISABLED = (
    "Switching profile is disabled on the remote HTTP transport; omit profile to use the server active profile."
)


def _norm_param(value: Any) -> Any:
    """Canonicalise a parameter for fingerprinting: strings are stripped + lower-cased (enum-like values)."""
    if isinstance(value, str):
        return value.strip().lower()
    if isinstance(value, (list, tuple)):
        return [_norm_param(v) for v in value]
    return value


_FREE_TEXT_PARAMS = frozenset({"prompt", "scene_id", "video_media_id", "start_frame_media_id",
                               "end_frame_media_id", "base_image_media_id", "reference_media_ids",
                               "project_id", "output_path"})


def _params_fingerprint(params: dict[str, Any] | None) -> str | None:
    """Stable SHA-256 of the output-affecting tool parameters (``None`` when no params are supplied).

    Used so that reusing an ``idempotency_key`` with changed parameters (e.g. 16:9 -> 9:16) is rejected
    instead of silently replaying the old job. Enum-like values (model / aspect / resolution / target)
    are normalised so a retry that differs only by case or whitespace is still a replay; ids and prompt
    text are only stripped, never case-folded.
    """
    if params is None:
        return None
    canon: dict[str, Any] = {}
    for k, v in params.items():
        if k in _FREE_TEXT_PARAMS:
            canon[k] = [x.strip() if isinstance(x, str) else x for x in v] if isinstance(v, list) else (
                v.strip() if isinstance(v, str) else v
            )
        else:
            canon[k] = _norm_param(v)
    blob = json.dumps(canon, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


SERVER_INSTRUCTIONS = (
    "Drive Google Flow (flow.google.com) over MCP.\n"
    "Key Remote & Production Semantics:\n"
    "1. Remote Image & Video Upload (no human needed): Call `flow_upload_image(image_base64=..., file_name=...)` "
    "(<= 15 MiB / 15,728,640 decoded bytes; PNG/JPEG/WebP) OR `flow_create_upload_link(kind='image')` + HTTP PUT "
    "(<= 20 MiB / 20,971,520 bytes, 30m TTL) for keyframes/references. For own 3-15s video footage editing, call "
    "`flow_upload_video(video_base64=...)` (<= 15 MiB) or `flow_create_upload_link(kind='video')` + HTTP PUT / "
    "`video_url` (<= 100 MiB / 104,857,600 bytes, 30m TTL; MP4/MOV/WebM/M4V/3GP/AVI), then `flow_edit_video` "
    "(Omni 1.2 Flash `jIps6`) or `flow_extend_video(duration_seconds=3..10)`.\n"
    "2. Direct Asset Download: When HTTP file transfer is active (always enabled on HTTPS OAuth deployments), "
    "generated media, `flow_get_media`, and `flow_scene_export_mp4` return `download_link` (unauthenticated "
    "HMAC-SHA256 HTTPS URL, 24h / 86,400s TTL, with `X-GFlow-Bytes` & `X-GFlow-SHA256` headers). "
    "Scene export MP4s have a 7-day retention period.\n"
    "3. Use one MCP server per GFLOW_HOME. Reuse `idempotency_key` for the same operation and parameters "
    "while the job is in flight or retained (7 days, up to 2,000 jobs). Poll `flow_poll_media(job_id=...)`. "
    "Check `flow_scheduler_status` locally before submitting more work. Respect retry_after_seconds. "
    "On risk or quota stops, ask the operator for help. Never resubmit a job after a poll error. "
    "Generation polling (default 25s, max 35s) also stops after 50s including submission. Submission itself can take longer. If the response was lost, poll by key "
    "and check project media or exports before resubmitting. Missing records can mean duplicate charges on retry.\n"
    "4. Background rotation and reactive recovery are independent opt-ins, both off by default. "
    "On AUTH_EXPIRED stop and ask the operator to run gflow login. "
    "All tool failures return structured JSON with `error_code` in "
    "{`AUTH_EXPIRED`, `QUOTA_EXCEEDED`, `INVALID_INPUT`, `RATE_LIMITED`, `RISK_CHALLENGED`, `UPSTREAM_ERROR`, `NOT_FOUND`}. "
    "On `RISK_CHALLENGED` (`PUBLIC_ERROR_UNUSUAL_ACTIVITY` / `USER_BANNED`, `retriable=false`), STOP automated retries immediately.\n"
    "5. Verified Concurrency & Limits: Max 4 concurrent active Google Flow video renders per account "
    "(`PUBLIC_ERROR_CONCURRENT_LIMIT_REACHED` -> `RATE_LIMITED`); batch `count` 1..4; max 3 `reference_media_ids`; "
    "max 4 concurrent `/files/ul` HTTP uploads; max 4 concurrent `/files/dl` HTTP downloads."
)

ClientFactory = Callable[[], FlowClient]


def _detect_and_validate_image_bytes(
    raw: bytes,
    *,
    file_name: str = "frame.png",
    explicit_mime: str | None = None,
    max_bytes: int = MAX_INLINE_IMAGE_BYTES,
) -> tuple[str, str]:
    """Validate image size & magic bytes (`PNG`, `JPEG`, `WebP`); return `(mime_type, normalized_filename)`."""
    if not raw:
        raise ValidationError("Uploaded image data is empty.")
    if len(raw) > max_bytes:
        limit_mib = max_bytes / (1024 * 1024)
        raise ValidationError(
            f"Image size ({len(raw)} bytes) exceeds limit ({limit_mib:.0f} MiB). "
            "Use flow_create_upload_link + HTTP PUT for images up to 20 MiB (20,971,520 bytes), or compress the image."
        )

    detected_mime: str | None = None
    default_ext = ".png"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        detected_mime = "image/png"
        default_ext = ".png"
    elif raw.startswith(b"\xff\xd8\xff"):
        detected_mime = "image/jpeg"
        default_ext = ".jpg"
    elif len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        detected_mime = "image/webp"
        default_ext = ".webp"

    if detected_mime is None:
        raise ValidationError(
            "Unsupported image format (invalid magic bytes). Supported formats: PNG, JPEG, WebP."
        )

    if explicit_mime:
        clean_mime = explicit_mime.split(";")[0].strip().lower()
        if clean_mime not in ("image/png", "image/jpeg", "image/jpg", "image/webp"):
            raise ValidationError(
                f"Unsupported mime_type {explicit_mime!r}. Supported: image/png, image/jpeg, image/webp."
            )

    clean_name = Path(file_name.strip() or f"frame{default_ext}").name
    if "." not in clean_name:
        clean_name = f"{clean_name}{default_ext}"
    if len(clean_name) > 256:
        raise ValidationError("file_name must not exceed 256 characters.")
    return detected_mime, clean_name


def _decode_base64_image(data_b64: str) -> bytes:
    """Decode raw base64 or `data:image/...;base64,...` string into bytes."""
    cleaned = data_b64.strip()
    if not cleaned:
        raise ValidationError("image_base64 must not be empty.")
    if cleaned.startswith("data:"):
        comma = cleaned.find(",")
        if comma == -1:
            raise ValidationError("Malformed data URL in image_base64.")
        cleaned = cleaned[comma + 1 :].strip()
    # Fast pre-check before allocating huge buffer
    if len(cleaned) > int(MAX_INLINE_IMAGE_BYTES * 1.4) + 1024:
        raise ValidationError(
            f"image_base64 exceeds the {MAX_INLINE_IMAGE_BYTES // (1024 * 1024)} MiB inline limit. "
            "Use flow_create_upload_link + HTTP PUT (up to 20 MiB) instead."
        )
    try:
        return base64.b64decode(cleaned, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise ValidationError(f"Invalid base64 encoding in image_base64: {exc}") from exc


def _detect_and_validate_video_bytes(
    raw: bytes,
    *,
    file_name: str = "clip.mp4",
    explicit_mime: str | None = None,
    max_bytes: int = MAX_INLINE_VIDEO_BYTES,
) -> tuple[str, str]:
    """Validate video size & magic bytes (`MP4`, `MOV`, `WebM`, `M4V`, `3GP`, `AVI`)."""
    if not raw:
        raise ValidationError("Uploaded video data is empty.")
    if len(raw) > max_bytes:
        limit_mib = max_bytes / (1024 * 1024)
        raise ValidationError(
            f"Video size ({len(raw)} bytes) exceeds limit ({limit_mib:.0f} MiB). "
            "Use flow_create_upload_link(kind='video') + HTTP PUT for videos up to 100 MiB (104,857,600 bytes)."
        )

    detected = detect_video_mime(raw)
    if detected is None:
        raise ValidationError(
            "Unsupported video format (invalid magic bytes). Supported formats: MP4, MOV (QuickTime), WebM, M4V, 3GP, AVI."
        )
    detected_mime, default_ext = detected

    if explicit_mime:
        clean_mime = explicit_mime.split(";")[0].strip().lower()
        if clean_mime not in ALLOWED_VIDEO_MIMES:
            raise ValidationError(
                f"Unsupported video mime_type {explicit_mime!r}. Supported: {', '.join(sorted(ALLOWED_VIDEO_MIMES))}."
            )

    clean_name = Path(file_name.strip() or f"clip{default_ext}").name
    if "." not in clean_name:
        clean_name = f"{clean_name}{default_ext}"
    if len(clean_name) > 256:
        raise ValidationError("file_name must not exceed 256 characters.")
    return detected_mime, clean_name


def _decode_base64_video(data_b64: str) -> bytes:
    """Decode raw base64 or `data:video/...;base64,...` string into bytes."""
    cleaned = data_b64.strip()
    if not cleaned:
        raise ValidationError("video_base64 must not be empty.")
    if cleaned.startswith("data:"):
        comma = cleaned.find(",")
        if comma == -1:
            raise ValidationError("Malformed data URL in video_base64.")
        cleaned = cleaned[comma + 1 :].strip()
    if len(cleaned) > int(MAX_INLINE_VIDEO_BYTES * 1.4) + 1024:
        raise ValidationError(
            f"video_base64 exceeds the {MAX_INLINE_VIDEO_BYTES // (1024 * 1024)} MiB inline limit. "
            "Use flow_create_upload_link(kind='video') + HTTP PUT (up to 100 MiB) instead."
        )
    try:
        return base64.b64decode(cleaned, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise ValidationError(f"Invalid base64 encoding in video_base64: {exc}") from exc


def _utc_iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(
        ts if ts is not None else time.time(),
        tz=timezone.utc,
    ).strftime("%Y-%m-%dT%H:%M:%SZ")


class _ClientManager:
    """Loop-bound lifecycle & background cookie-keepalive manager for ``FlowClient``."""

    def __init__(
        self,
        factory: ClientFactory,
        *,
        keepalive_interval: float = 0.0,
        profile: str | None = None,
        storage_path: Path | None = None,
    ) -> None:
        self._storage_path = storage_path
        self._version: tuple[int, int, int, int] | None = None
        self._profile = profile
        self.scheduler: GenerationScheduler | None = None
        self._factory = factory
        self._keepalive_interval = keepalive_interval if keepalive_enabled() else 0.0
        self._client: FlowClient | None = None
        self._lock = asyncio.Lock()
        self._keepalive_task: asyncio.Task[None] | None = None
        self._started_at: str = _utc_iso()
        self._last_attempt_ts: float | None = None
        self._last_success_ts: float | None = None
        self._attempt_count: int = 0
        self._success_count: int = 0
        self._last_status: str = "idle" if self._keepalive_interval <= 0 else "starting"

    async def get(self) -> FlowClient:
        async with self._lock:
            guard = self.scheduler.session() if self.scheduler else (
                risk_scope(self._profile) if self._profile else nullcontext()
            )
            with guard:
                return await self._get_locked()

    async def _get_locked(self) -> FlowClient:
        # Only observe the operator's file on demand. Never replay a failed call.
        version = None
        if self._storage_path is not None and not auto_recover_enabled():
            version = _session_version(self._storage_path)
            if self._client is not None and version != self._version:
                stale, self._client = self._client, None
                await stale.close()
        if self._client is None:
            client = self._factory()
            await client.__aenter__()
            provider = getattr(client, "_recaptcha", None)
            if provider is not None:
                provider.mcp_keepalive_scheduled = self.keepalive_scheduled
            self._client = client
            self._version = version
        return self._client

    async def _run_single_rotation(self) -> None:
        if not keepalive_enabled():
            return
        if self._profile:
            try:
                check_profile(self._profile)
            except GFlowError:
                self._last_status = "paused"
                return
        self._attempt_count += 1
        self._last_attempt_ts = time.time()
        try:
            client = await self.get()
            await self._rotate_client(client)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if isinstance(exc, AuthError) and not auto_recover_enabled():
                self._last_status = "auth_expired"
                self._keepalive_interval = 0.0
                return
            self._last_status = f"error: {type(exc).__name__}"
            if isinstance(exc, GFlowError):
                persist_risk(self._profile, exc)

    async def _rotate_client(self, client: FlowClient) -> None:
        if hasattr(client, "keepalive_rotate"):
            ok = await client.keepalive_rotate()
            if ok:
                self._success_count += 1
                self._last_success_ts = time.time()
                self._last_status = "ok"
            elif (
                hasattr(client, "_storage_state_path")
                and get_auth_expired_cooldown_remaining(client._storage_state_path) > 0
            ):
                self._last_status = "auth_expired_backoff"
            elif (
                hasattr(client, "_storage_state_path")
                and get_rotation_cooldown_remaining(client._storage_state_path) > 0
            ):
                self._last_status = "rate_limited_backoff"
            else:
                self._last_status = "skipped_or_noop"
        else:
            self._last_status = "unsupported_mock"

    def renewal_telemetry(self) -> dict[str, Any]:
        cooldown = 0.0
        if self._client is not None and hasattr(self._client, "_storage_state_path"):
            cooldown = get_rotation_cooldown_remaining(self._client._storage_state_path)
        next_due = (
            _utc_iso(self._last_attempt_ts + max(self._keepalive_interval, cooldown))
            if (self._keepalive_interval > 0 and self._last_attempt_ts is not None)
            else None
        )
        return {
            "enabled": self._keepalive_interval > 0,
            "interval_seconds": int(self._keepalive_interval),
            "auto_recover": auto_recover_enabled(),
            "mechanism": "RotateCookies" if self._keepalive_interval > 0 else "disabled",
            "on_failure_error_code": "AUTH_EXPIRED",
            "on_failure_operator_action": "Run 'gflow login' on the server host",
            "started_at": self._started_at,
            "last_rotation_attempt_at": (
                _utc_iso(self._last_attempt_ts) if self._last_attempt_ts is not None else None
            ),
            "last_rotation_succeeded_at": (
                _utc_iso(self._last_success_ts) if self._last_success_ts is not None else None
            ),
            "next_scheduled_rotation_at": next_due,
            "rotation_attempt_count": self._attempt_count,
            "rotation_success_count": self._success_count,
            "last_rotation_status": self._last_status,
        }

    def keepalive_scheduled(self) -> bool:
        task = self._keepalive_task
        return self._keepalive_interval > 0 and task is not None and not task.done() and not task.cancelling()

    def start_background_keepalive(self) -> None:
        if self._keepalive_interval <= 0 or self._keepalive_task is not None:
            return

        async def _loop() -> None:
            await self._run_single_rotation()
            while self._keepalive_interval > 0:
                jittered = self._keepalive_interval * random.uniform(0.9, 1.1)
                cooldown = 0.0
                if self._client is not None and hasattr(self._client, "_storage_state_path"):
                    cooldown = get_rotation_cooldown_remaining(self._client._storage_state_path)
                await asyncio.sleep(max(jittered, cooldown))
                await self._run_single_rotation()

        self._keepalive_task = asyncio.create_task(_loop())

    async def close(self) -> None:
        if self._keepalive_task is not None:
            self._keepalive_task.cancel()
            try:
                await self._keepalive_task
            except (asyncio.CancelledError, Exception):
                pass
            self._keepalive_task = None

        async with self._lock:
            if self._client is not None:
                client = self._client
                self._client = None
                await client.close()


def _serialize_media(item: MediaItem, ft: FileTransferConfig | None) -> dict[str, Any]:
    data = item.to_dict()
    data["media_id"] = item.id
    if ft is not None and item.id and item.download_url:
        data.update(ft.download_link_for_media(item.id))
    return data


def _read_bundled_doc(name: str) -> str:
    """Read a connector doc: from the installed package (``gflow/mcp/_docs``, added at
    wheel build time) or, in a source checkout, from the repo's ``docs/`` folder."""
    here = Path(__file__).resolve().parent
    for path in (here / "_docs" / name, here.parents[2] / "docs" / name):
        if path.is_file():
            return path.read_text(encoding="utf-8")
    return SERVER_INSTRUCTIONS


def _post_submit_action(exc: GFlowError) -> str:
    """Retry only the read when the server already accepted the job."""
    if exc.next_action == "retry" and exc.retriable and exc.error_code == ERR_UPSTREAM_ERROR:
        return "wait"
    return exc.next_action if exc.next_action in {"wait", "reauth", "retry_after"} else "reconcile"


def create_server(
    *,
    profile: str | None = None,
    client_factory: ClientFactory | None = None,
    auth: AuthProvider | None = None,
    file_transfer: FileTransferConfig | None = None,
    job_store: JobStore | None = None,
    keepalive_interval: float | None = None,
    restricted: bool = False,
) -> FastMCP:
    """Construct the ``gflow`` FastMCP server with all Google Flow tools registered.

    ``restricted=True`` (used by the public HTTP transport) confines ``output_path`` writes to the
    exports directory, disables server-local ``file_path`` reads, and forbids switching ``profile``.
    """
    resolved_profile = get_active_profile(profile)
    default_keepalive = (
        DEFAULT_KEEPALIVE_INTERVAL_SECONDS if client_factory is None else 0.0
    )
    effective_keepalive = (
        default_keepalive if keepalive_interval is None else keepalive_interval
    )

    def default_client() -> FlowClient:
        client = FlowClient.from_storage(profile=resolved_profile)
        client._stats_source = "mcp"
        return client

    factory = client_factory or default_client
    manager = _ClientManager(
        factory, keepalive_interval=effective_keepalive, profile=resolved_profile,
        storage_path=get_storage_state_path(resolved_profile) if client_factory is None else None,
    )
    # The packaged entrypoint already holds the lease and passes its store.
    # Embedded servers using the default store must also protect initial pruning.
    with server_lease() if job_store is None else nullcontext():
        jobs = job_store or JobStore()

    @asynccontextmanager
    async def lifespan(_server: FastMCP) -> AsyncIterator[dict[str, Any]]:
        with server_lease() if job_store is None else nullcontext():
            if job_store is None:
                jobs.reload_before_serving()
            manager.start_background_keepalive()
            try:
                yield {"profile": resolved_profile}
            finally:
                await manager.close()

    mcp = FastMCP(
        name=SERVER_NAME,
        instructions=SERVER_INSTRUCTIONS,
        lifespan=lifespan,
        auth=auth,
    )
    rate_limiter = GenerationRateLimiter.from_env()
    scheduler = GenerationScheduler(rate_limiter, jobs=jobs, profile=resolved_profile)
    manager.scheduler = scheduler
    mcp._gflow_rate_limiter = rate_limiter  # type: ignore[attr-defined]

    if file_transfer is not None:
        from ._fileroutes import prune_expired_exports, register_file_routes

        prune_expired_exports()
        register_file_routes(mcp, file_transfer, manager.get, scheduler)

    async def _poll_soft(
        client: FlowClient,
        media_ids: list[str],
        *,
        wait: bool,
        wait_timeout_seconds: float,
    ) -> tuple[str, list[MediaItem]]:
        """Poll media status; if soft timeout expires while still running, return running state cleanly."""
        bounded_timeout = max(1.0, min(float(wait_timeout_seconds), MAX_SOFT_WAIT_SECONDS))
        expected = {mid.strip() for mid in media_ids if mid.strip()}
        delays = poll_delays()
        deadline = time.monotonic() + bounded_timeout
        while True:
            items = await scheduler.poll(client, media_ids)
            if any(it.status == "failed" for it in items):
                return "failed", items
            ready = {it.id for it in items if it.download_url}
            if expected and expected <= ready:
                return "completed", items
            remaining = deadline - time.monotonic()
            if not wait or remaining <= 0:
                return "running", items
            await asyncio.sleep(min(next(delays), max(0.0, deadline - time.monotonic())))

    def _with_effective_project(params: dict[str, Any] | None) -> dict[str, Any] | None:
        """Replace an omitted ``project_id`` with the profile's active project so the idempotency
        fingerprint reflects the project the job will really target."""
        if params is None or "project_id" not in params:
            return params
        pid = params.get("project_id")
        if isinstance(pid, str) and pid.strip():
            return params
        try:
            active = load_context(resolved_profile).get("project_id")
        except Exception:
            active = None
        return {**params, "project_id": active}

    async def _generation_poll(
        client: FlowClient, record: dict[str, Any], wait: bool, timeout: float, deadline: float,
    ) -> tuple[str, list[MediaItem]]:
        # Only bound the waiter. The job is durable and scheduler.poll shields shared reads.
        remaining = deadline - time.monotonic()
        if remaining > 0:
            budget = asyncio.timeout(remaining)
            try:
                async with budget:
                    return await _poll_soft(
                        client, record["media_ids"], wait=wait, wait_timeout_seconds=timeout,
                    )
            except TimeoutError:
                if not budget.expired():
                    raise
        return record["status"], []

    async def _run_media_generation_job(
        *,
        op: str,
        idempotency_key: str | None,
        wait: bool,
        wait_timeout_seconds: float,
        submit_coro_fn: Callable[[FlowClient], Any],
        expected_quote: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + GENERATION_RESPONSE_BUDGET_SECONDS
        client = await manager.get()

        async def _submit(_job_id: str) -> dict[str, Any]:
            async with scheduler.guard(f"flow_{op}", (params or {}).get("count", 1), job_id=_job_id):
                if expected_quote is not None:
                    await verify_quote(client, op, params or {}, expected_quote)
                from .._observe import quote_checked
                token = quote_checked.set(expected_quote is not None)
                try:
                    submitted_items: list[MediaItem] = await submit_coro_fn(client)
                finally:
                    quote_checked.reset(token)
                mids = [it.id for it in submitted_items if it.id]
                scheduler.track(_job_id, mids)
            proj_id = submitted_items[0].project_id if submitted_items else None
            return {
                "kind": "media",
                "status": "running",
                "project_id": proj_id,
                "media_ids": mids,
            }

        record, replayed = await jobs.submit_or_reuse(
            op=op,
            idempotency_key=idempotency_key,
            submit_fn=_submit,
            params_fingerprint=_params_fingerprint(_with_effective_project(params)),
        )
        if replayed:
            event(resolved_profile, "job_reused")
        media_ids: list[str] = list(record.get("media_ids") or [])
        try:
            status, items = await _generation_poll(client, record, wait, wait_timeout_seconds, deadline)
        except GFlowError as exc:
            # The submission is durable. Only the subsequent poll may be retried.
            action = _post_submit_action(exc)
            raise GFlowError(
                f"Job already submitted. Do not resubmit. Resume with flow_poll_media "
                f"using job_id={record['job_id']} or the same idempotency_key. {exc}",
                error_code=exc.error_code, retriable=action == "retry_after" and exc.retriable,
                charged="maybe", next_action=action,
                details={
                    **exc.details, "job_id": record["job_id"], "media_ids": media_ids,
                    "resume_tool": "flow_poll_media", "resubmit": False,
                },
            ) from exc
        if items or status != record["status"]:
            await jobs.update_job(record["job_id"], {"status": status})
        return {
            "job_id": record["job_id"],
            "status": status,
            "idempotency_key": record.get("idempotency_key"),
            "idempotent_replay": replayed,
            "project_id": record.get("project_id"),
            "media_ids": media_ids,
            "items": [_serialize_media(it, file_transfer) for it in items],
        }

    # ── 0. Connector Documentation Resources (`gflow://docs/...`) ────────────

    def _confine_output_path(fn: Callable[..., Any]) -> Callable[..., Any]:
        """In restricted mode, force ``output_path`` to resolve inside the exports directory before the tool runs."""
        if not restricted:
            return fn
        sig = inspect.signature(fn)

        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            bound = sig.bind_partial(*args, **kwargs)
            raw = bound.arguments.get("output_path")
            if raw is not None:
                from . import _fileroutes

                safe = resolve_confined_output(raw, _fileroutes.get_exports_dir())
                bound.arguments["output_path"] = str(safe)
            return await fn(*bound.args, **bound.kwargs)

        return wrapper

    @mcp.resource("gflow://docs/connector")
    def connector_reference_doc() -> str:
        """Canonical Google Flow MCP `CONNECTOR.md` with verified limits, concurrency caps, TTLs, auto-renewal, and full error table."""
        return _read_bundled_doc("CONNECTOR.md")

    @mcp.resource("gflow://docs/limits")
    def connector_limits_doc() -> str:
        """Detailed Google Flow MCP verified limits, retention windows, and `PublicAitkError` code mapping."""
        return _read_bundled_doc("MCP_CONNECTOR_LIMITS.md")

    # ── Tool groups (see tools_*.py) ─────────────────────────────────────────
    ctx = ToolContext(
        mcp=mcp,
        manager=manager,
        jobs=jobs,
        scheduler=scheduler,
        file_transfer=file_transfer,
        restricted=restricted,
        resolved_profile=resolved_profile,
        poll_soft=_poll_soft,
        with_effective_project=_with_effective_project,
        run_media_generation_job=_run_media_generation_job,
        confine_output_path=_confine_output_path,
    )
    # Registration order matches the original single-file layout (tool listing order).
    for group in (tools_account, tools_media, tools_generate, tools_scene, tools_inspect, tools_image, tools_plan, tools_batch):
        group.register(ctx)

    return mcp


# Tool-group modules import helpers from this module, so they are imported last,
# once every name above exists. This keeps import-time binding identical to the
# original single-file server.
from . import tools_account, tools_batch, tools_generate, tools_image, tools_inspect, tools_media, tools_plan, tools_scene  # noqa: E402
