"""Media inspection, image/video upload, frame capture and downloads."""

from __future__ import annotations

from .._polling import DEFAULT_POLL_INTERVAL

import dataclasses
from collections.abc import Sequence
import math
import mimetypes
from pathlib import Path
from typing import Any

from .._mcp_pause import check_profile
from .._proto import (
    RPC_GET_MEDIA,
    RPC_SAVE_VIDEO_FRAME,
    RPC_UPLOAD_IMAGE,
    build_save_video_frame_req,
    build_upload_image_req,
    parse_generation_response,
    parse_media_item,
    parse_video_upload_response,
)

from .._request_trace import RequestTrace
from .._stats import event
from .._write_history import VIDEO_UPLOAD
from .._session_policy import auto_recover_enabled
from ..exceptions import (
    AuthError,
    GenerationError,
    NotFoundError,
    ValidationError,
)
from ..media_probe import detect_video_mime, measure_mp4_dimensions, measure_mp4_duration
from ..paths import get_default_output_dir
from ..types import (
    MediaItem,
)


from ._base import MAX_VIDEO_UPLOAD_BYTES, ALLOWED_VIDEO_MIMES, ClientBase


class RemoteMediaId(str):
    """An explicit Flow reference. Never interpret it as a local upload path."""


class _MediaMixin(ClientBase):
    # ── Media Inspection, Upload, Frame Capture & Download ───────────────────

    async def get_media(self, media_id: str) -> MediaItem:
        mid = media_id.strip()
        if not mid:
            raise ValidationError("media_id must not be empty.")
        raw = await self._rpc.call(RPC_GET_MEDIA, [mid])
        item = parse_media_item(raw)
        if not item:
            raise NotFoundError(f"Media item {mid!r} not found.")
        return item

    async def _call_guarded(
        self,
        action: str,
        project_id: str,
        build_fn: Any,
    ) -> Any:
        """Execute a reCAPTCHA-protected mutation via same-page Chrome fetch, with 1-shot auth recovery."""
        check_profile(self._profile)
        if hasattr(self._recaptcha, "call_guarded_rpc"):
            trace = RequestTrace(self._profile, "browser")
            try:
                return await self._recaptcha.call_guarded_rpc(action, project_id, build_fn, trace=trace)
            except AuthError:
                if not auto_recover_enabled():
                    raise
                trace.recovering()
                recovered_jar = await self._recover_session()
                await self._rpc.replace_cookies(recovered_jar)
                return await self._recaptcha.call_guarded_rpc(action, project_id, build_fn, trace=trace)

        token = await self._recaptcha.get_token(action)
        rpc_id, req = build_fn(token)
        return await self._rpc.call(rpc_id, req, source_path=f"/project/{project_id}")

    async def upload_image(
        self,
        project_id: str | None,
        source: str | Path | bytes,
        *,
        file_name: str | None = None,
        mime_type: str | None = None,
        is_hidden: bool = False,
    ) -> MediaItem:
        pid = await self.resolve_project_id(project_id)
        if isinstance(source, (str, Path)):
            path = Path(source).expanduser()
            if not path.is_file():
                raise ValidationError(f"Image file does not exist: {path}")
            image_bytes = path.read_bytes()
            fname = file_name or path.name
            guessed, _ = mimetypes.guess_type(fname)
            mtype = mime_type or guessed or "image/png"
        else:
            image_bytes = source
            fname = file_name or "upload.png"
            mtype = mime_type or "image/png"

        raw = await self._call_guarded(
            "UPLOAD_IMAGE",
            pid,
            lambda tok: (
                RPC_UPLOAD_IMAGE,
                build_upload_image_req(
                    pid,
                    image_bytes,
                    mime_type=mtype,
                    file_name=fname,
                    recaptcha_token=tok,
                    is_hidden=is_hidden,
                ),
            ),
        )
        items = parse_generation_response(raw)
        if not items:
            raise GenerationError(f"Image upload succeeded but returned no MediaItem: {raw}")
        return await self.get_media(items[0].id)

    async def upload_images(
        self,
        project_id: str | None,
        sources: Sequence[str | Path | bytes],
        *,
        is_hidden: bool = False,
    ) -> list[MediaItem]:
        """Upload multiple reference/frame images sequentially within a single warm browser session."""
        if not sources:
            raise ValidationError("sources must contain at least one image.")
        pid = await self.resolve_project_id(project_id)
        uploaded: list[MediaItem] = []
        for src in sources:
            uploaded.append(await self.upload_image(pid, src, is_hidden=is_hidden))
        return uploaded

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
        """Upload own video footage (MP4/MOV/WebM/M4V/3GP/AVI, <= 100 MiB) into Google Flow.

        Uses Flow's Scotty resumable upload endpoint (``/upload/v1/flow/upload/video/{project_id}``).
        When ``wait=True`` (default), polls until server-side processing completes and the video is
        ready for ``edit_video`` / ``extend_video`` / download.
        """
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

        if isinstance(source, (str, Path)):
            path = Path(source).expanduser()
            if not path.is_file():
                raise ValidationError(f"Video file does not exist: {path}")
            video_bytes = path.read_bytes()
            fname = file_name or path.name
            guessed, _ = mimetypes.guess_type(fname)
            explicit_mime = mime_type or guessed
        else:
            video_bytes = source
            fname = file_name or "upload.mp4"
            explicit_mime = mime_type

        if not video_bytes:
            raise ValidationError("Uploaded video data is empty.")
        if len(video_bytes) > MAX_VIDEO_UPLOAD_BYTES:
            raise ValidationError(
                f"Video size ({len(video_bytes)} bytes) exceeds Google Flow's 100 MiB ({MAX_VIDEO_UPLOAD_BYTES} bytes) upload limit."
            )

        clean_name = Path(fname.strip() or "upload.mp4").name
        if len(clean_name) > 256:
            raise ValidationError("file_name must not exceed 256 characters.")

        detected = detect_video_mime(video_bytes)
        if detected is None:
            raise ValidationError(
                "Unsupported video format (invalid magic bytes). Supported formats: MP4, MOV (QuickTime), WebM, M4V, 3GP, AVI."
            )
        detected_mime, default_ext = detected
        if "." not in clean_name:
            clean_name = f"{clean_name}{default_ext}"

        if explicit_mime:
            clean_mime = explicit_mime.split(";")[0].strip().lower()
            if clean_mime not in ALLOWED_VIDEO_MIMES:
                raise ValidationError(
                    f"Unsupported video mime_type {explicit_mime!r}. Supported: {', '.join(sorted(ALLOWED_VIDEO_MIMES))}."
                )
        mtype = detected_mime

        pid = await self.resolve_project_id(project_id)
        event(self._profile, VIDEO_UPLOAD)
        raw = await self._rpc.upload_video_scotty(
            pid,
            video_bytes,
            file_name=clean_name,
            mime_type=mtype,
            trim_start_seconds=trim_start_seconds,
            trim_end_seconds=trim_end_seconds,
        )
        item = parse_video_upload_response(raw, project_id=pid, mime_type=mtype)
        if item is None:
            raise GenerationError(f"Video upload succeeded but returned no MediaItem: {raw}")
        # MediaItem is frozen: fill in locally probed metadata with dataclasses.replace.
        if item.duration_seconds is None:
            probed_dur = measure_mp4_duration(video_bytes)
            if probed_dur is not None:
                item = dataclasses.replace(item, duration_seconds=probed_dur)
        if item.width is None or item.height is None:
            probed_dims = measure_mp4_dimensions(video_bytes)
            if probed_dims is not None:
                item = dataclasses.replace(
                    item, width=probed_dims[0], height=probed_dims[1], dimensions_source="measured_mp4"
                )
        if not wait:
            return item
        polled = await self.poll_media(
            [item.id],
            wait=True,
            poll_interval=poll_interval,
            timeout=timeout,
        )
        return polled[0] if polled else item

    async def _ensure_media_id(self, project_id: str, ref_or_path: str | Path) -> str:
        """Accept either an existing Flow `media_id` UUID or a local image file path."""
        if isinstance(ref_or_path, RemoteMediaId):
            return str(ref_or_path)
        s = str(ref_or_path).strip()
        candidate_path = Path(s).expanduser()
        if candidate_path.is_file():
            uploaded = await self.upload_image(project_id, candidate_path)
            return uploaded.id
        return s

    async def _ensure_video_media_id(self, project_id: str, ref_or_path: str | Path) -> str:
        """Accept either an existing Flow video `media_id` UUID or a local video file path."""
        if isinstance(ref_or_path, RemoteMediaId):
            return str(ref_or_path)
        s = str(ref_or_path).strip()
        candidate_path = Path(s).expanduser()
        if candidate_path.is_file():
            uploaded = await self.upload_video(project_id, candidate_path, wait=True)
            return uploaded.id
        return s

    async def save_video_frame(
        self,
        project_id: str | None,
        video_media_id: str,
        timestamp_seconds: float = 0.0,
        *,
        file_name: str = "frame.png",
        fetch_details: bool = True,
    ) -> MediaItem:
        """Extract a still frame from an existing Flow video clip as a reusable image MediaItem."""
        pid = await self.resolve_project_id(project_id)
        req = build_save_video_frame_req(
            pid,
            video_media_id.strip(),
            timestamp_seconds,
            file_name=file_name,
        )
        raw = await self._rpc.call(RPC_SAVE_VIDEO_FRAME, req, source_path=f"/project/{pid}")
        items = parse_generation_response(raw)
        if not items:
            raise GenerationError(f"Frame capture returned no MediaItem: {raw}")
        # Batch callers persist the returned ID before making a separate read.
        return await self.get_media(items[0].id) if fetch_details else items[0]

    async def download_media(
        self,
        media: str | MediaItem,
        output_path: str | Path | None = None,
    ) -> Path:
        item = await self.get_media(media) if isinstance(media, str) else media
        if not item.download_url:
            item = await self.get_media(item.id)
        url = item.download_url
        if not url:
            raise GenerationError(
                f"Media {item.id} has no downloadable URL yet (status={item.status})."
            )

        data, ctype = await self._rpc.download_bytes(url)
        ext = ".mp4" if (item.media_type == "video" or (ctype and "video" in ctype)) else ".jpg"
        if ctype and "png" in ctype:
            ext = ".png"

        if output_path is not None:
            out = Path(output_path).expanduser()
            if out.is_dir():
                out = out / f"gflow_{item.media_type}_{item.id[:8]}{ext}"
        else:
            out = get_default_output_dir() / f"gflow_{item.media_type}_{item.id[:8]}{ext}"

        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        return out

    async def download_url(self, url: str, output_path: str | Path) -> Path:
        """Download a Flow-hosted asset URL (e.g. an image layer's ``download_url``) to ``output_path``."""
        if not url:
            raise ValidationError("download_url requires a non-empty URL.")
        data, _ctype = await self._rpc.download_bytes(url)
        out = Path(output_path).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        return out
