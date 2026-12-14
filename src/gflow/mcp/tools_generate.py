"""Nano Banana image and Veo / Omni video generation MCP tools."""

from __future__ import annotations

import math
from typing import Any


from .. import _model_policy as defaults
from .._proto import (
    resolve_video_aspect,
    resolve_video_model_key,
    video_generation_mode,
    resolve_video_resolution,
)
from .._validate import check_image_request
from ..client import (
    MAX_EDIT_VIDEO_SECONDS,
    MIN_EDIT_VIDEO_SECONDS,
)
from ..exceptions import ValidationError
from ._errors import structured_tool
from ._toolctx import ToolContext
from .server import (DEFAULT_SOFT_WAIT_SECONDS)


def register(ctx: ToolContext) -> None:
    """Register this group's tools on ``ctx.mcp`` (called from ``create_server``)."""
    mcp = ctx.mcp
    _poll_soft = ctx.poll_soft
    _with_effective_project = ctx.with_effective_project
    _run_media_generation_job = ctx.run_media_generation_job
    _confine_output_path = ctx.confine_output_path

    # ── 4. Nano Banana Image & Veo / Omni Video Generation Tools ─────────────

    @mcp.tool()
    @structured_tool
    async def flow_generate_image(
        prompt: str,
        project_id: str | None = None,
        model: str = defaults.IMAGE,
        aspect_ratio: str = "16:9",
        count: int = 1,
        reference_media_ids: list[str] | None = None,
        base_image_media_id: str | None = None,
        seed: int | None = None,
        idempotency_key: str | None = None,
        max_credits: int | None = None,
        wait: bool = True,
        wait_timeout_seconds: float = DEFAULT_SOFT_WAIT_SECONDS,
        expected_quote: str | None = None,
    ) -> dict[str, Any]:
        """Generate Nano Banana images (`3`=BELUGA_THINKING_MED [Nano Banana 3, default], `pro`=GEM_PIX_2, `2`/`2.1`=BELUGA, `lite`=HARBOR_SEAL).

        Pass expected_quote from flow_preflight (quote_id) to stop on changes.
        Native 1K/2K selection is unavailable. Do not promise a specific native size.
        Nano Banana 3 accepts up to 14 reference images. Check flow_preflight for retirement warnings.
        Returns `job_id`, `status`, `media_ids`, and `items` (each with `media_id` & 24h `download_link`).
        Use `idempotency_key` to reuse an in-flight or retained job with matching parameters.
        """
        if not prompt.strip():
            raise ValidationError("prompt must not be empty.")
        check_image_request(model, aspect_ratio=aspect_ratio, count=count,
                            n_references=len(reference_media_ids or []))

        return await _run_media_generation_job(
            op="generate_image",
            params={
                "prompt": prompt,
                "project_id": project_id,
                "model": model,
                "aspect_ratio": aspect_ratio,
                "count": count,
                "reference_media_ids": list(reference_media_ids) if reference_media_ids else None,
                "base_image_media_id": base_image_media_id,
                "seed": seed,
            },
            idempotency_key=idempotency_key,
            expected_quote=expected_quote,
            wait=wait,
            wait_timeout_seconds=wait_timeout_seconds,
            submit_coro_fn=lambda client: client.generate_image(
                project_id,
                prompt,
                model=model,
                aspect_ratio=aspect_ratio,
                count=count,
                references=list(reference_media_ids) if reference_media_ids else None,
                base_image=base_image_media_id,
                seed=seed,
                max_credits=max_credits,
                wait=False,
            ),
        )

    @mcp.tool()
    @structured_tool
    async def flow_generate_video(
        prompt: str,
        project_id: str | None = None,
        model: str = defaults.VIDEO,
        aspect_ratio: str = "16:9",
        resolution: str = "720p",
        duration_seconds: int | None = None,
        count: int = 1,
        start_frame_media_id: str | None = None,
        end_frame_media_id: str | None = None,
        reference_media_ids: list[str] | None = None,
        scene_id: str | None = None,
        seed: int | None = None,
        idempotency_key: str | None = None,
        max_credits: int | None = None,
        wait: bool = True,
        wait_timeout_seconds: float = DEFAULT_SOFT_WAIT_SECONDS,
        expected_quote: str | None = None,
    ) -> dict[str, Any]:
        """Generate video clips in Google Flow using Omni 1.2 Flash (`omni`, default, 3..10s free, up to 15s paid) or Veo 3.1 (`fast`, `quality`, `lite`).

        Pass expected_quote from flow_preflight (quote_id) to stop on changes.
        Use 720p or Omni 360p. Higher resolutions require a separate, potentially paid upscale.
        Use duration in flow_preflight and duration_seconds here. Defaults match across tools. On not_listed or disabled,
        check flow_capabilities(offline=false) before proposing a different model.
        Omit duration_seconds for the default (4s on Omni, 8 on Veo). Only Omni accepts
        a duration override in this client. Frames and references are mutually exclusive.
        Modes automatically selected from supplied inputs:
        - Text-to-Video: only `prompt`
        - Start-Frame Image-to-Video: `start_frame_media_id`
        - Start + End Frame Interpolation: `start_frame_media_id` + `end_frame_media_id` (`3..10s` on `omni`, `8s` on Veo 3.1)
        - Multi-Reference R2V: `reference_media_ids` (1..3 media IDs)

        Persists the job before polling. Polling (default 25s, max 35s) stops when the generation
        call reaches 50s including submission. Submission itself may take longer. For a running
        job, use `flow_poll_media(job_id=...)` to fetch the finished `download_link`.
        Use `idempotency_key` to reuse an in-flight or retained job with matching parameters.
        """
        if not prompt.strip():
            raise ValidationError("prompt must not be empty.")
        if not 1 <= count <= 4:
            raise ValidationError("count must be between 1 and 4.")
        if reference_media_ids and len(reference_media_ids) > 3:
            raise ValidationError("reference_media_ids supports at most 3 reference images.")
        _, is_portrait = resolve_video_aspect(aspect_ratio)
        resolve_video_resolution(resolution)
        v_mode = video_generation_mode(
            start=bool(start_frame_media_id), end=bool(end_frame_media_id), references=bool(reference_media_ids)
        )
        if duration_seconds is None:
            duration_seconds = defaults.generation_seconds(model)
        resolve_video_model_key(
            model,
            mode=v_mode,
            is_portrait=is_portrait,
            duration_seconds=duration_seconds,
            resolution=resolution,
        )

        return await _run_media_generation_job(
            op="generate_video",
            params={
                "prompt": prompt,
                "project_id": project_id,
                "model": model,
                "aspect_ratio": aspect_ratio,
                "resolution": resolution,
                "duration_seconds": duration_seconds,
                "count": count,
                "start_frame_media_id": start_frame_media_id,
                "end_frame_media_id": end_frame_media_id,
                "reference_media_ids": list(reference_media_ids) if reference_media_ids else None,
                "scene_id": scene_id,
                "seed": seed,
            },
            idempotency_key=idempotency_key,
            expected_quote=expected_quote,
            wait=wait,
            wait_timeout_seconds=wait_timeout_seconds,
            submit_coro_fn=lambda client: client.generate_video(
                project_id,
                prompt,
                model=model,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
                duration_seconds=duration_seconds,
                count=count,
                start_frame=start_frame_media_id,
                end_frame=end_frame_media_id,
                references=list(reference_media_ids) if reference_media_ids else None,
                scene_id=scene_id,
                seed=seed,
                max_credits=max_credits,
                wait=False,
            ),
        )

    @mcp.tool()
    @structured_tool
    async def flow_extend_video(
        video_media_id: str,
        prompt: str,
        project_id: str | None = None,
        model: str = defaults.VIDEO,
        aspect_ratio: str = "16:9",
        resolution: str = "720p",
        duration_seconds: int = defaults.EXTENSION_SECONDS,
        reference_media_ids: list[str] | None = None,
        idempotency_key: str | None = None,
        max_credits: int | None = None,
        wait: bool = True,
        wait_timeout_seconds: float = DEFAULT_SOFT_WAIT_SECONDS,
        expected_quote: str | None = None,
    ) -> dict[str, Any]:
        """Extend an existing Flow video clip (`video_media_id`) with `duration_seconds` (`3..10` for Omni 1.2 Flash, default `8`), `job_id`, & `idempotency_key` safety.

        Omni requires a verified subscription even for short extensions.
        Check extension_eligibility in flow_preflight before a new submission.

        Pass expected_quote from flow_preflight (quote_id) to stop on changes.
        """
        if not prompt.strip():
            raise ValidationError("prompt must not be empty.")
        if not video_media_id.strip():
            raise ValidationError("video_media_id must not be empty.")
        if reference_media_ids and len(reference_media_ids) > 3:
            raise ValidationError("reference_media_ids supports at most 3 reference images.")
        _, is_portrait = resolve_video_aspect(aspect_ratio)
        resolve_video_resolution(resolution)
        resolve_video_model_key(
            model,
            mode="EXTEND_VIDEO",
            is_portrait=is_portrait,
            duration_seconds=duration_seconds,
            resolution=resolution,
        )

        return await _run_media_generation_job(
            op="extend_video",
            params={
                "video_media_id": video_media_id,
                "prompt": prompt,
                "project_id": project_id,
                "model": model,
                "aspect_ratio": aspect_ratio,
                "resolution": resolution,
                "duration_seconds": duration_seconds,
                "reference_media_ids": list(reference_media_ids) if reference_media_ids else None,
            },
            idempotency_key=idempotency_key,
            expected_quote=expected_quote,
            wait=wait,
            wait_timeout_seconds=wait_timeout_seconds,
            submit_coro_fn=lambda client: client.extend_video(
                project_id,
                video_media_id,
                prompt,
                model=model,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
                duration_seconds=duration_seconds,
                references=list(reference_media_ids) if reference_media_ids else None,
                max_credits=max_credits,
                wait=False,
            ),
        )

    @mcp.tool()
    @structured_tool
    async def flow_edit_video(
        video_media_id: str,
        prompt: str,
        project_id: str | None = None,
        model: str = defaults.VIDEO_EDIT,
        aspect_ratio: str | None = None,
        resolution: str = "720p",
        start_time_seconds: float | None = None,
        end_time_seconds: float | None = None,
        reference_media_ids: list[str] | None = None,
        count: int = 1,
        seed: int | None = None,
        idempotency_key: str | None = None,
        max_credits: int | None = None,
        wait: bool = True,
        wait_timeout_seconds: float = DEFAULT_SOFT_WAIT_SECONDS,
        expected_quote: str | None = None,
    ) -> dict[str, Any]:
        """Conversationally edit an uploaded or generated 3-15s video clip (`video_media_id`) by prompt using Omni 1.2 Flash (`jIps6`).

        Entry edits are limited to 10 seconds. Pricing depends on duration.
        No confirmed edit quote is available. A credit cap or stale quote blocks
        new submissions. Never remove a user's budget to bypass this stop.
        Upload your own 3-15s clip first via `flow_upload_video` or `flow_create_upload_link(kind='video')`.
        When `aspect_ratio` is omitted, the source clip's orientation (`16:9` / `9:16` / `1:1`) is preserved automatically.
        Optionally narrow the edited segment with `start_time_seconds` / `end_time_seconds` (3..10s free, up to 15s paid)
        and attach up to 3 image `reference_media_ids`.
        """
        if not prompt.strip():
            raise ValidationError("prompt must not be empty.")
        if not video_media_id.strip():
            raise ValidationError("video_media_id must not be empty.")
        if isinstance(count, bool) or not 1 <= count <= 4:
            raise ValidationError("count must be between 1 and 4.")
        if reference_media_ids and len(reference_media_ids) > 3:
            raise ValidationError("reference_media_ids supports at most 3 reference images.")
        if start_time_seconds is not None:
            if isinstance(start_time_seconds, bool) or not math.isfinite(float(start_time_seconds)):
                raise ValidationError("start_time_seconds must be a finite number.")
            if start_time_seconds < 0:
                raise ValidationError("start_time_seconds must be >= 0.")
        if end_time_seconds is not None:
            if isinstance(end_time_seconds, bool) or not math.isfinite(float(end_time_seconds)):
                raise ValidationError("end_time_seconds must be a finite number.")
            eff_s = float(start_time_seconds) if start_time_seconds is not None else 0.0
            if end_time_seconds <= eff_s:
                raise ValidationError("end_time_seconds must be greater than start_time_seconds.")
            span = float(end_time_seconds) - eff_s
            if span < MIN_EDIT_VIDEO_SECONDS or span > MAX_EDIT_VIDEO_SECONDS:
                raise ValidationError(
                    f"Edit clip window must be between {int(MIN_EDIT_VIDEO_SECONDS)} and "
                    f"{int(MAX_EDIT_VIDEO_SECONDS)} seconds (got {span:.2f}s)."
                )
        is_portrait = False
        if aspect_ratio is not None and aspect_ratio.strip():
            _, is_portrait = resolve_video_aspect(aspect_ratio)
        resolve_video_resolution(resolution)
        resolve_video_model_key(
            model,
            mode="EDIT_VIDEO",
            is_portrait=is_portrait,
            resolution=resolution,
        )

        return await _run_media_generation_job(
            op="edit_video",
            params={
                "video_media_id": video_media_id,
                "prompt": prompt,
                "project_id": project_id,
                "model": model,
                "aspect_ratio": aspect_ratio,
                "resolution": resolution,
                "start_time_seconds": start_time_seconds,
                "end_time_seconds": end_time_seconds,
                "reference_media_ids": list(reference_media_ids) if reference_media_ids else None,
                "count": count,
                "seed": seed,
            },
            idempotency_key=idempotency_key,
            expected_quote=expected_quote,
            wait=wait,
            wait_timeout_seconds=wait_timeout_seconds,
            submit_coro_fn=lambda client: client.edit_video(
                project_id,
                video_media_id,
                prompt,
                model=model,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
                start_time_seconds=start_time_seconds,
                end_time_seconds=end_time_seconds,
                references=list(reference_media_ids) if reference_media_ids else None,
                count=count,
                seed=seed,
                allow_local_paths=False,
                max_credits=max_credits,
                wait=False,
            ),
        )

    @mcp.tool()
    @structured_tool
    async def flow_upsample_video(
        video_media_id: str,
        target: str = "1080p",
        aspect_ratio: str | None = None,
        project_id: str | None = None,
        idempotency_key: str | None = None,
        max_credits: int | None = None,
        wait: bool = True,
        wait_timeout_seconds: float = DEFAULT_SOFT_WAIT_SECONDS,
    ) -> dict[str, Any]:
        """Upsample an existing 720p Flow video clip (`video_media_id`) to `1080p` or `4k` (auto-preserves 9:16 / 16:9 aspect ratio when `aspect_ratio` is omitted).

        Duration pricing is unverified. A credit cap blocks new upscales.
        """
        if not video_media_id.strip():
            raise ValidationError("video_media_id must not be empty.")
        is_portrait = False
        if aspect_ratio is not None and aspect_ratio.strip():
            _, is_portrait = resolve_video_aspect(aspect_ratio)
        resolve_video_model_key(target, mode="UPSAMPLE_VIDEO", is_portrait=is_portrait)
        resolve_video_resolution(target)

        return await _run_media_generation_job(
            op="upsample_video",
            params={
                "video_media_id": video_media_id,
                "target": target,
                "aspect_ratio": aspect_ratio,
                "project_id": project_id,
            },
            idempotency_key=idempotency_key,
            wait=wait,
            wait_timeout_seconds=wait_timeout_seconds,
            submit_coro_fn=lambda client: client.upsample_video(
                project_id,
                video_media_id,
                target=target,
                aspect_ratio=aspect_ratio,
                max_credits=max_credits,
                wait=False,
            ),
        )
