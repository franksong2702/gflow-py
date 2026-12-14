"""Upload, frame-capture and media-inspection MCP tools."""

from __future__ import annotations

import hashlib
import math
import mimetypes
from pathlib import Path
from typing import Any, Literal

import httpx

from ..exceptions import NotFoundError, ValidationError
from ..media_probe import measure_mp4_dimensions
from ._errors import structured_tool
from ._jobs import UNCERTAIN_STATUS
from ._ssrf import ImageFetchError, fetch_public_image, fetch_public_media
from ._toolctx import ToolContext
from .server import (MAX_INLINE_IMAGE_BYTES, MAX_URL_FETCH_IMAGE_BYTES, MAX_INLINE_VIDEO_BYTES, MAX_URL_FETCH_VIDEO_BYTES, DEFAULT_SOFT_WAIT_SECONDS, _FILE_PATH_DISABLED, _VIDEO_FILE_PATH_DISABLED, _detect_and_validate_image_bytes, _decode_base64_image, _detect_and_validate_video_bytes, _decode_base64_video, _serialize_media)


def register(ctx: ToolContext) -> None:
    """Register this group's tools on ``ctx.mcp`` (called from ``create_server``)."""
    mcp = ctx.mcp
    manager = ctx.manager
    scheduler = ctx.scheduler
    jobs = ctx.jobs
    file_transfer = ctx.file_transfer
    restricted = ctx.restricted
    _poll_soft = ctx.poll_soft
    _with_effective_project = ctx.with_effective_project
    _run_media_generation_job = ctx.run_media_generation_job
    _confine_output_path = ctx.confine_output_path

    # ── 3. Upload, Frame Capture & Media Inspection Tools ────────────────────

    @mcp.tool()
    @structured_tool
    async def flow_upload_image(
        file_path: str | None = None,
        image_base64: str | None = None,
        image_url: str | None = None,
        file_name: str = "frame.png",
        mime_type: str | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        """Upload an image (PNG, JPEG, or WebP) into Google Flow and return its `media_id`.

        Supply exactly ONE of:
        - `image_base64`: Remote-friendly inline base64 data (raw base64 or `data:image/...;base64,...`, max 15 MiB decoded).
        - `image_url`: HTTP/HTTPS image URL reachable by the server (max 20 MiB / 20,971,520 bytes). On public HTTP deployments only `https://` URLs on public hosts are accepted.
        - `file_path`: Server-local filesystem path (for local M15 / stdio callers, max 20 MiB).

        The returned `media_id` can be passed directly to `flow_generate_video(start_frame_media_id=..., end_frame_media_id=..., reference_media_ids=[...])` or `flow_generate_image`.
        """
        provided = [
            name
            for name, val in (
                ("file_path", file_path),
                ("image_base64", image_base64),
                ("image_url", image_url),
            )
            if val is not None and str(val).strip()
        ]
        if len(provided) != 1:
            raise ValidationError(
                "Provide exactly one of `image_base64`, `image_url`, or `file_path`."
            )

        scheduler.check_mutation()
        client = await manager.get()

        if image_base64 is not None and image_base64.strip():
            raw_bytes = _decode_base64_image(image_base64)
            detected_mime, clean_name = _detect_and_validate_image_bytes(
                raw_bytes,
                file_name=file_name,
                explicit_mime=mime_type,
                max_bytes=MAX_INLINE_IMAGE_BYTES,
            )
            with scheduler.mutation():
                item = await client.upload_image(
                    project_id,
                    raw_bytes,
                    file_name=clean_name,
                    mime_type=detected_mime,
                )
            return _serialize_media(item, file_transfer)

        if image_url is not None and image_url.strip():
            u = image_url.strip()
            if restricted:
                # Public HTTP mode: `image_url` is untrusted input. Use the SSRF-hardened fetcher
                # (https only, public addresses only, pinned IP, manually re-validated redirects,
                # streamed size cap, generic errors that never echo the URL or upstream details).
                try:
                    raw_bytes = await fetch_public_image(u, max_bytes=MAX_URL_FETCH_IMAGE_BYTES)
                except ImageFetchError as exc:
                    raise ValidationError(str(exc)) from None
            else:
                if not (u.startswith("https://") or u.startswith("http://")):
                    raise ValidationError("image_url must start with http:// or https://.")
                try:
                    async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as http:
                        resp = await http.get(u)
                        resp.raise_for_status()
                        raw_bytes = resp.content
                except httpx.HTTPError as exc:
                    raise ValidationError(f"Could not fetch image_url {u!r}: {exc}") from exc
            detected_mime, clean_name = _detect_and_validate_image_bytes(
                raw_bytes,
                file_name=file_name,
                explicit_mime=mime_type,
                max_bytes=MAX_URL_FETCH_IMAGE_BYTES,
            )
            with scheduler.mutation():
                item = await client.upload_image(
                    project_id,
                    raw_bytes,
                    file_name=clean_name,
                    mime_type=detected_mime,
                )
            return _serialize_media(item, file_transfer)

        assert file_path is not None
        if restricted:
            raise ValidationError(_FILE_PATH_DISABLED)
        local = Path(file_path).expanduser()
        if not local.is_file():
            raise NotFoundError(f"Local image file does not exist on server: {local}")
        raw_bytes = local.read_bytes()
        guessed, _ = mimetypes.guess_type(local.name)
        detected_mime, clean_name = _detect_and_validate_image_bytes(
            raw_bytes,
            file_name=local.name,
            explicit_mime=mime_type or guessed,
            max_bytes=MAX_URL_FETCH_IMAGE_BYTES,
        )
        with scheduler.mutation():
            item = await client.upload_image(
                project_id,
                raw_bytes,
                file_name=clean_name,
                mime_type=detected_mime,
            )
        return _serialize_media(item, file_transfer)

    @mcp.tool()
    @structured_tool
    async def flow_upload_video(
        file_path: str | None = None,
        video_base64: str | None = None,
        video_url: str | None = None,
        file_name: str = "clip.mp4",
        mime_type: str | None = None,
        trim_start_seconds: float | None = None,
        trim_end_seconds: float | None = None,
        project_id: str | None = None,
        wait: bool = True,
        wait_timeout_seconds: float = DEFAULT_SOFT_WAIT_SECONDS,
    ) -> dict[str, Any]:
        """Upload own video footage (MP4/MOV/WebM/M4V/3GP/AVI) into Google Flow and return its `media_id`.

        Supply exactly ONE of:
        - `video_base64`: Remote-friendly inline base64 data (max 15 MiB decoded). For larger clips up to 100 MiB, use `flow_create_upload_link(kind='video')` + HTTP PUT.
        - `video_url`: HTTP/HTTPS video URL reachable by the server (max 100 MiB / 104,857,600 bytes). On public HTTP deployments only `https://` URLs on public hosts are accepted.
        - `file_path`: Server-local filesystem path (for local stdio callers only, max 100 MiB).

        Optionally pass `trim_start_seconds` and `trim_end_seconds` to trim during upload (e.g. to a 3..15s window).
        Server-side transcoding usually takes ~15-25s; if it exceeds `wait_timeout_seconds`, returns
        `status='running'` with `media_id` so you can poll via `flow_poll_media(media_ids=[media_id])`
        before calling `flow_edit_video`.
        """
        provided = [
            name
            for name, val in (
                ("file_path", file_path),
                ("video_base64", video_base64),
                ("video_url", video_url),
            )
            if val is not None and str(val).strip()
        ]
        if len(provided) != 1:
            raise ValidationError(
                "Provide exactly one of `video_base64`, `video_url`, or `file_path`."
            )
        if (trim_start_seconds is None) != (trim_end_seconds is None):
            raise ValidationError("Provide both trim_start_seconds and trim_end_seconds, or neither.")
        if trim_start_seconds is not None and trim_end_seconds is not None:
            if (
                isinstance(trim_start_seconds, bool)
                or isinstance(trim_end_seconds, bool)
                or not math.isfinite(float(trim_start_seconds))
                or not math.isfinite(float(trim_end_seconds))
            ):
                raise ValidationError("trim_start_seconds and trim_end_seconds must be finite numbers.")
            if trim_start_seconds < 0:
                raise ValidationError("trim_start_seconds must be >= 0.")
            if trim_end_seconds <= trim_start_seconds:
                raise ValidationError("trim_end_seconds must be greater than trim_start_seconds.")

        if file_path is not None and file_path.strip() and restricted:
            raise ValidationError(_VIDEO_FILE_PATH_DISABLED)

        scheduler.check_mutation()
        client = await manager.get()

        if video_base64 is not None and video_base64.strip():
            raw_bytes = _decode_base64_video(video_base64)
            detected_mime, clean_name = _detect_and_validate_video_bytes(
                raw_bytes,
                file_name=file_name,
                explicit_mime=mime_type,
                max_bytes=MAX_INLINE_VIDEO_BYTES,
            )
        elif video_url is not None and video_url.strip():
            u = video_url.strip()
            if restricted:
                try:
                    raw_bytes = await fetch_public_media(
                        u,
                        max_bytes=MAX_URL_FETCH_VIDEO_BYTES,
                        timeout=60.0,
                        accept="video/mp4,video/quicktime,video/webm,video/*;q=0.8",
                        error_prefix="video_url",
                    )
                except ImageFetchError as exc:
                    raise ValidationError(str(exc)) from None
            else:
                if not (u.startswith("https://") or u.startswith("http://")):
                    raise ValidationError("video_url must start with http:// or https://.")
                try:
                    async with httpx.AsyncClient(follow_redirects=True, timeout=60.0) as http:
                        resp = await http.get(u)
                        resp.raise_for_status()
                        raw_bytes = resp.content
                except httpx.HTTPError as exc:
                    raise ValidationError(f"Could not fetch video_url {u!r}: {exc}") from exc
            detected_mime, clean_name = _detect_and_validate_video_bytes(
                raw_bytes,
                file_name=file_name,
                explicit_mime=mime_type,
                max_bytes=MAX_URL_FETCH_VIDEO_BYTES,
            )
        else:
            assert file_path is not None
            local = Path(file_path).expanduser()
            if not local.is_file():
                raise NotFoundError(f"Local video file does not exist on server: {local}")
            raw_bytes = local.read_bytes()
            guessed, _ = mimetypes.guess_type(local.name)
            detected_mime, clean_name = _detect_and_validate_video_bytes(
                raw_bytes,
                file_name=local.name,
                explicit_mime=mime_type or guessed,
                max_bytes=MAX_URL_FETCH_VIDEO_BYTES,
            )

        with scheduler.mutation():
            item = await client.upload_video(
                project_id,
                raw_bytes,
                file_name=clean_name,
                mime_type=detected_mime,
                trim_start_seconds=trim_start_seconds,
                trim_end_seconds=trim_end_seconds,
                wait=False,
            )
        if wait and not item.download_url:
            status, items = await _poll_soft(
                client,
                [item.id],
                wait=True,
                wait_timeout_seconds=wait_timeout_seconds,
            )
            final_item = items[0] if items else item
            data = _serialize_media(final_item, file_transfer)
            data["status"] = status
            return data
        return _serialize_media(item, file_transfer)

    @mcp.tool()
    @structured_tool
    async def flow_create_upload_link(
        project_id: str | None = None,
        label: str | None = None,
        kind: Literal["image", "video"] = "image",
    ) -> dict[str, Any]:
        """Mint a single-use HTTPS `/files/ul/{token}` endpoint (30m TTL) for large image or video uploads.

        - `kind='image'` (default): max 20 MiB (`PNG`/`JPEG`/`WebP`) for keyframes/references.
        - `kind='video'`: max 100 MiB (`MP4`/`MOV`/`WebM`/`M4V`/`3GP`/`AVI`) for own-footage video editing.
          Supports optional `?filename=clip.mp4&trim_start=0&trim_end=10&wait=1` query params.

        Supports BOTH:
        1. Automated VM binary PUT/POST (no human needed, zero base64 LLM token overhead):
           `PUT <upload_url>?filename=frame.png` (or `clip.mp4`) with raw bytes -> immediately returns JSON `{"status": "completed", "media_id": "..."}`.
        2. Browser picker UI (if opened via GET in a browser), followed by `flow_check_upload(upload_id)`.
        """
        if file_transfer is None:
            raise ValidationError(
                "Signed HTTP upload links require HTTP transport with GFLOW_MCP_PUBLIC_URL or "
                "GFLOW_MCP_OAUTH_BASE_URL configured. Use flow_upload_image / flow_upload_video instead."
            )
        eff_label = (
            label
            if label is not None
            else ("Source video clip (3-15s)" if kind == "video" else "Reference or start-frame image")
        )
        client = await manager.get()
        with scheduler.mutation():
            pid = await client.resolve_project_id(project_id)
        return file_transfer.create_upload_link(pid, label=eff_label, kind=kind)

    @mcp.tool()
    @structured_tool
    async def flow_check_upload(upload_id: str) -> dict[str, Any]:
        """Check status of a single-use `upload_id` from `flow_create_upload_link` and retrieve its `media_id`."""
        if file_transfer is None:
            raise ValidationError("HTTP file transfer is not enabled on this transport.")
        st = file_transfer.jti_store.status(upload_id.strip())
        if st.get("status") == "unknown_or_expired":
            raise NotFoundError(f"Upload ID {upload_id!r} was not found or has expired.")
        return st

    @mcp.tool()
    @structured_tool
    async def flow_save_video_frame(
        video_media_id: str,
        timestamp_seconds: float = 0.0,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        """Extract a still frame from an existing Flow video clip at `timestamp_seconds` and return its reusable image `media_id`."""
        if timestamp_seconds < 0:
            raise ValidationError("timestamp_seconds must be >= 0.")
        client = await manager.get()
        with scheduler.mutation():
            item = await client.save_video_frame(
                project_id,
                video_media_id,
                timestamp_seconds=timestamp_seconds,
            )
        return _serialize_media(item, file_transfer)

    @mcp.tool()
    @structured_tool
    @_confine_output_path
    async def flow_get_media(
        media_id: str,
        include_checksum: bool = False,
        output_path: str | None = None,
        verify_dimensions: bool = False,
    ) -> dict[str, Any]:
        """Fetch full metadata + 24h signed `download_link` for a `media_id`.

        Set `include_checksum=True` to also return exact `file_size_bytes` and `sha256` from the server.
        Metadata `width`/`height` may be inferred from the aspect-ratio code
        (`dimensions_source='inferred_from_aspect'`). Set `verify_dimensions=True` (implied by
        `include_checksum=True`) to download the MP4 and measure the real frame size from its `tkhd` box:
        returns `measured_width`, `measured_height`, `dimensions_source='measured_mp4'` and
        `dimension_mismatch=True` when the measured size differs from the metadata.
        """
        client = await manager.get()
        with scheduler.session():
            item = await client.get_media(media_id)
        data = _serialize_media(item, file_transfer)
        data.setdefault("dimensions_source", getattr(item, "dimensions_source", None))
        is_video = item.media_type == "video" or (item.mime_type or "").startswith("video/")
        want_probe = is_video and (include_checksum or verify_dimensions)
        raw_bytes: bytes | None = None
        if output_path is not None:
            # Download once to disk, then checksum/probe the saved file (no second download).
            with scheduler.session():
                saved = await client.download_media(item, output_path=output_path)
            data["saved_path"] = str(saved)
            if include_checksum or want_probe:
                raw_bytes = saved.read_bytes()
        elif (include_checksum or want_probe) and item.download_url:
            with scheduler.session():
                raw_bytes, _ = await client._rpc.download_bytes(item.download_url)
        if include_checksum and raw_bytes is not None:
            data["file_size_bytes"] = len(raw_bytes)
            data["sha256"] = hashlib.sha256(raw_bytes).hexdigest()
        if want_probe:
            measured = measure_mp4_dimensions(raw_bytes) if raw_bytes is not None else None
            if measured is not None:
                m_w, m_h = measured
                data["measured_width"] = m_w
                data["measured_height"] = m_h
                data["dimensions_source"] = "measured_mp4"
                data["width"] = m_w
                data["height"] = m_h
                if item.width is not None and item.height is not None:
                    mismatch = (item.width, item.height) != (m_w, m_h)
                    data["dimension_mismatch"] = mismatch
                    if mismatch:
                        data["metadata_width"] = item.width
                        data["metadata_height"] = item.height
                        data["metadata_dimensions_source"] = getattr(item, "dimensions_source", None)
                else:
                    data["dimension_mismatch"] = None
            elif verify_dimensions:
                data["dimension_probe_failed"] = True
        return data

    @mcp.tool()
    @structured_tool
    async def flow_poll_media(
        media_ids: list[str] | None = None,
        job_id: str | None = None,
        idempotency_key: str | None = None,
        wait: bool = False,
        timeout_seconds: float = DEFAULT_SOFT_WAIT_SECONDS,
    ) -> dict[str, Any]:
        """Query generation or export progress by `job_id`, exact `idempotency_key`, or `media_ids`.

        Use `job_id` if the same key was used for multiple operations.
        """
        resolved_job_id: str | None = None
        record: dict[str, Any] | None = None
        if job_id or idempotency_key:
            record = jobs.lookup(job_id=job_id, idempotency_key=idempotency_key)
            resolved_job_id = str(record["job_id"])
            if record.get("kind") == "scene_export":
                if record.get("profile", ctx.resolved_profile) != ctx.resolved_profile:
                    raise NotFoundError("Export not found for this profile.")
                if record.get("step_export"):
                    from ._scene_export import public_export
                    return public_export(ctx, record)
                return record
            if record.get("status") == UNCERTAIN_STATUS:
                # Submission outcome unknown: there are no media IDs to poll. Reconcile instead.
                return record
            if not media_ids:
                media_ids = list(record.get("media_ids") or [])

        if not media_ids:
            raise ValidationError(
                "Provide `job_id`, `idempotency_key`, or a non-empty `media_ids` list."
            )

        client = await manager.get()
        status, items = await _poll_soft(
            client,
            media_ids,
            wait=wait,
            wait_timeout_seconds=timeout_seconds,
        )
        if resolved_job_id:
            await jobs.update_job(resolved_job_id, {"status": status})
        return {
            "job_id": resolved_job_id,
            "status": status,
            "media_ids": list(media_ids),
            "items": [_serialize_media(it, file_transfer) for it in items],
        }
