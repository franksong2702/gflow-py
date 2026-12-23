"""Veo / Omni video generation, extend, edit, upsample and media polling."""

from __future__ import annotations

from .. import _model_policy as defaults
from .._polling import DEFAULT_POLL_INTERVAL, poll_delays

import asyncio
import time
from pathlib import Path
from typing import Any

from .._observe import observe, dispatch
from .._proto import (
    RPC_POLL_STATUS,
    build_generate_video_req,
    build_poll_status_req,
    parse_generation_response,
    resolve_video_aspect,
    resolve_video_model_key,
    resolve_video_resolution,
)

from ..exceptions import (
    AuthError,
    ERR_UPSTREAM_ERROR,
    GenerationError,
    NotFoundError,
    QuotaExceededError,
    RateLimitedError,
    RiskChallengedError,
    RpcError,
    ValidationError,
)
from ..capabilities import catalog_status
from .._validate import EXTENSION_REQUIREMENT, extension_eligibility
from .._validate import check_edit_request, check_long_omni, check_video_request, omni_limit, omni_paid
from ..types import (
    MediaItem,
)


from ._base import MIN_EDIT_VIDEO_SECONDS, ClientBase, submitted_wait


def _is_risk(item: MediaItem | None) -> bool:
    text = (item.error_message or "").lower() if item and item.status == "failed" else ""
    return "unusual_activity" in text or "user_banned" in text


class _VideoMixin(ClientBase):
    # ── Video Generation (Text, Start Frame, Start+End, Refs, Extend, Upsample, Omni) ──

    @observe
    async def generate_video(
        self,
        project_id: str | None,
        prompt: str,
        *,
        model: str = defaults.VIDEO,
        aspect_ratio: str = "16:9",
        resolution: str = "720p",
        duration_seconds: int | None = None,
        count: int = 1,
        start_frame: str | Path | None = None,
        end_frame: str | Path | None = None,
        references: list[str | Path] | None = None,
        scene_id: str | None = None,
        scene_position: int | None = None,
        seed: int | None = None,
        wait: bool = True,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        timeout: float = 600.0,
        max_credits: int | None = None,
    ) -> list[MediaItem]:
        if duration_seconds is None:
            duration_seconds = defaults.generation_seconds(model)
        valid_vid_keys = await self._get_valid_model_keys("video")
        plan = check_video_request(
            model,
            aspect_ratio=aspect_ratio,
            resolution=resolution,
            duration_seconds=duration_seconds,
            count=count,
            start=bool(start_frame),
            end=bool(end_frame),
            n_references=len(references or []),
            valid_keys=valid_vid_keys,
        )
        if plan.requires_paid:
            check_long_omni(omni_paid(await self._video_tier(), self._cached_paygate_tier), plan.model_key)
        await self._enforce_credit_budget(plan.model_key, kind="video", count=count, max_credits=max_credits)

        pid = await self.resolve_project_id(project_id)
        start_id = await self._ensure_media_id(pid, start_frame) if start_frame else None
        end_id = await self._ensure_media_id(pid, end_frame) if end_frame else None
        ref_ids = [await self._ensure_media_id(pid, r) for r in (references or [])]

        expected_uuids: list[str] = []

        def _build_vid(tok: str | None) -> tuple[str, Any]:
            nonlocal expected_uuids
            r_id, r_payload, uuids = build_generate_video_req(
                pid,
                prompt,
                model=model,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
                duration_seconds=duration_seconds,
                count=count,
                start_frame_media_id=start_id,
                end_frame_media_id=end_id,
                reference_media_ids=ref_ids if ref_ids else None,
                scene_id=scene_id,
                scene_position=scene_position,
                recaptcha_token=tok,
                seed=seed,
                valid_video_model_keys=valid_vid_keys,
            )
            expected_uuids = uuids
            return r_id, r_payload

        dispatch()
        raw = await self._call_guarded("VIDEO_GENERATION", pid, _build_vid)
        items = parse_generation_response(raw)
        media_ids = [it.id for it in items] if items else expected_uuids

        if not wait:
            return items if items else [MediaItem(id=mid, project_id=pid, media_type="pending", status="running") for mid in media_ids]

        with submitted_wait(media_ids):
            return await self.poll_media(media_ids, wait=True, poll_interval=poll_interval, timeout=timeout)

    @observe
    async def extend_video(
        self,
        project_id: str | None,
        video_media_id: str,
        prompt: str,
        *,
        model: str = defaults.VIDEO,
        aspect_ratio: str = "16:9",
        resolution: str = "720p",
        duration_seconds: int = defaults.EXTENSION_SECONDS,
        start_frame_index: int | None = None,
        end_frame_index: int | None = None,
        references: list[str | Path] | None = None,
        wait: bool = True,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        timeout: float = 600.0,
        max_credits: int | None = None,
    ) -> list[MediaItem]:
        valid_vid_keys = await self._get_valid_model_keys("video")
        plan = check_video_request(
            model,
            mode="EXTEND_VIDEO",
            aspect_ratio=aspect_ratio,
            resolution=resolution,
            duration_seconds=duration_seconds,
            n_references=len(references or []),
            valid_keys=valid_vid_keys,
        )
        if plan.requires_paid:
            status = catalog_status({m.enabled for m in self._cached_models or []
                                     if m.kind == "video" and m.key == plan.model_key})
            paid = status == "enabled" and omni_paid(await self._video_tier(), self._cached_paygate_tier)
            eligibility = extension_eligibility(paid, status)
            if eligibility != "confirmed":
                raise ValidationError(EXTENSION_REQUIREMENT, details={
                    "extension_eligibility": eligibility, "catalog_status": status, "model_key": plan.model_key,
                })
        await self._enforce_credit_budget(plan.model_key, kind="video", count=1, max_credits=max_credits)

        pid = await self.resolve_project_id(project_id)
        resolved_vid_id = await self._ensure_video_media_id(pid, video_media_id)
        ref_ids = [await self._ensure_media_id(pid, r) for r in (references or [])]
        expected_uuids: list[str] = []

        def _build_ext(tok: str | None) -> tuple[str, Any]:
            nonlocal expected_uuids
            r_id, r_payload, uuids = build_generate_video_req(
                pid,
                prompt,
                model=model,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
                duration_seconds=duration_seconds,
                extend_video_media_id=resolved_vid_id,
                extend_start_frame=start_frame_index,
                extend_end_frame=end_frame_index,
                reference_media_ids=ref_ids if ref_ids else None,
                recaptcha_token=tok,
                valid_video_model_keys=valid_vid_keys,
            )
            expected_uuids = uuids
            return r_id, r_payload

        dispatch()
        raw = await self._call_guarded("VIDEO_GENERATION", pid, _build_ext)
        items = parse_generation_response(raw)
        media_ids = [it.id for it in items] if items else expected_uuids
        if not wait:
            return items if items else [MediaItem(id=mid, project_id=pid, media_type="pending", status="running") for mid in media_ids]
        with submitted_wait(media_ids):
            return await self.poll_media(media_ids, wait=True, poll_interval=poll_interval, timeout=timeout)

    @observe
    async def edit_video(
        self,
        project_id: str | None,
        video: str | Path,
        prompt: str,
        *,
        model: str = defaults.VIDEO_EDIT,
        aspect_ratio: str | None = None,
        resolution: str = "720p",
        start_time_seconds: float | None = None,
        end_time_seconds: float | None = None,
        fps: int = 24,
        references: list[str | Path] | None = None,
        count: int = 1,
        seed: int | None = None,
        allow_local_paths: bool = True,
        wait: bool = True,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        timeout: float = 600.0,
        max_credits: int | None = None,
    ) -> list[MediaItem]:
        """Conversationally edit an uploaded or generated 3-15s video clip via Omni 1.2 (`jIps6`).

        ``video`` may be an existing Flow video ``media_id`` or a local video file path (auto-uploaded).
        When ``aspect_ratio`` is omitted, the source clip's orientation is preserved automatically.
        """
        valid_vid_keys = await self._get_valid_model_keys("video")
        # Prefer standard edits for verified plans. Pricing still uses the original service tier.
        tier = await self._video_tier()
        paid = omni_paid(tier, self._cached_paygate_tier)
        edit_tier = None if paid else tier
        resolved_key = check_edit_request(
            model,
            prompt=prompt,
            resolution=resolution,
            aspect_ratio=aspect_ratio,
            count=count,
            fps=fps,
            n_references=len(references or []),
            start_time_seconds=start_time_seconds,
            end_time_seconds=end_time_seconds,
            service_tier=edit_tier,
            valid_keys=valid_vid_keys,
        )
        max_edit_sec = omni_limit(paid, resolved_key)
        if end_time_seconds is not None and end_time_seconds - (start_time_seconds or 0) > 10:
            check_long_omni(paid, resolved_key)
        await self._enforce_credit_budget(resolved_key, kind="video", count=count, max_credits=max_credits,
                                          duration_pricing=True)

        pid = await self.resolve_project_id(project_id)
        src_str = str(video).strip()
        if not src_str:
            raise ValidationError("video must not be empty.")
        uploaded_item: MediaItem | None = None
        if allow_local_paths:
            cand_path = Path(src_str).expanduser()
            if cand_path.is_file():
                uploaded_item = await self.upload_video(pid, cand_path, wait=True)
                video_media_id = uploaded_item.id
            else:
                video_media_id = src_str
        else:
            video_media_id = src_str

        src_media: MediaItem | None = uploaded_item
        if src_media is None or not (src_media.width and src_media.height and src_media.duration_seconds):
            try:
                fetched = await self.get_media(video_media_id)
                if fetched is not None:
                    src_media = fetched
            except (AuthError, QuotaExceededError, RateLimitedError, RiskChallengedError):
                raise
            except Exception:
                pass

        eff_aspect = aspect_ratio.strip() if (aspect_ratio and aspect_ratio.strip()) else None
        if eff_aspect is None:
            if src_media is not None and src_media.width and src_media.height:
                if src_media.height > src_media.width:
                    eff_aspect = "9:16"
                elif src_media.width == src_media.height:
                    eff_aspect = "1:1"
                else:
                    eff_aspect = "16:9"
            else:
                eff_aspect = "16:9"
        resolve_video_aspect(eff_aspect)

        src_duration = (
            src_media.duration_seconds
            if (src_media is not None and src_media.duration_seconds and src_media.duration_seconds > 0)
            else None
        )
        eff_start = float(start_time_seconds) if start_time_seconds is not None else 0.0
        if end_time_seconds is not None:
            eff_end = float(end_time_seconds)
        elif src_duration is not None and src_duration > 0:
            if src_duration <= eff_start:
                raise ValidationError(
                    f"start_time_seconds ({eff_start}s) must be less than source video duration ({src_duration}s)."
                )
            eff_end = min(eff_start + max_edit_sec, float(src_duration))
            if (eff_end - eff_start) < (MIN_EDIT_VIDEO_SECONDS - 0.1):
                raise ValidationError(
                    f"Source video clip ({eff_end - eff_start:.2f}s) is shorter than the 3s minimum for Omni video editing."
                )
        else:
            # Missing source metadata must not turn a capped edit into an unbounded request.
            eff_end = eff_start + max_edit_sec

        edit_start_frame = round(eff_start * fps)
        edit_end_frame = round(eff_end * fps)

        ref_ids = (
            [await self._ensure_media_id(pid, r) for r in (references or [])]
            if allow_local_paths
            else [str(r).strip() for r in (references or []) if str(r).strip()]
        )
        expected_uuids: list[str] = []

        def _build_edit(tok: str | None) -> tuple[str, Any]:
            nonlocal expected_uuids
            r_id, r_payload, uuids = build_generate_video_req(
                pid,
                prompt,
                model=model,
                aspect_ratio=eff_aspect,
                resolution=resolution,
                count=count,
                edit_video_media_id=video_media_id,
                edit_start_frame=edit_start_frame,
                edit_end_frame=edit_end_frame,
                edit_start_time_seconds=eff_start,
                edit_end_time_seconds=eff_end,
                reference_media_ids=ref_ids if ref_ids else None,
                recaptcha_token=tok,
                seed=seed,
                service_tier=edit_tier,
                valid_video_model_keys=valid_vid_keys,
            )
            expected_uuids = uuids
            return r_id, r_payload

        dispatch()
        raw = await self._call_guarded("VIDEO_GENERATION", pid, _build_edit)
        items = parse_generation_response(raw)
        media_ids = [it.id for it in items] if items else expected_uuids
        if not wait:
            return items if items else [MediaItem(id=mid, project_id=pid, media_type="pending", status="running") for mid in media_ids]
        with submitted_wait(media_ids):
            return await self.poll_media(media_ids, wait=True, poll_interval=poll_interval, timeout=timeout)

    @observe
    async def upsample_video(
        self,
        project_id: str | None,
        video_media_id: str,
        *,
        target: str = "1080p",
        aspect_ratio: str | None = None,
        wait: bool = True,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        timeout: float = 600.0,
        max_credits: int | None = None,
    ) -> list[MediaItem]:
        eff_aspect = aspect_ratio
        if eff_aspect is None or not eff_aspect.strip():
            try:
                src_media = await self.get_media(video_media_id.strip())
                if src_media.width and src_media.height:
                    if src_media.height > src_media.width:
                        eff_aspect = "9:16"
                    elif src_media.width == src_media.height:
                        eff_aspect = "1:1"
                    else:
                        eff_aspect = "16:9"
                else:
                    eff_aspect = "16:9"
            except (AuthError, QuotaExceededError, RateLimitedError, RiskChallengedError):
                raise
            except Exception:
                eff_aspect = "16:9"

        _, is_portrait = resolve_video_aspect(eff_aspect)
        valid_vid_keys = await self._get_valid_model_keys("video")
        resolved_key, _ = resolve_video_model_key(
            target,
            mode="UPSAMPLE_VIDEO",
            is_portrait=is_portrait,
            extra_valid_keys=valid_vid_keys,
        )
        resolve_video_resolution(target)
        await self._enforce_credit_budget(resolved_key, kind="video", count=1, max_credits=max_credits,
                                          duration_pricing=True)

        pid = await self.resolve_project_id(project_id)
        expected_uuids: list[str] = []

        def _build_up(tok: str | None) -> tuple[str, Any]:
            nonlocal expected_uuids
            r_id, r_payload, uuids = build_generate_video_req(
                pid,
                "",
                model=target,
                aspect_ratio=eff_aspect,
                resolution=target,
                upsample_video_media_id=video_media_id.strip(),
                recaptcha_token=tok,
                valid_video_model_keys=valid_vid_keys,
            )
            expected_uuids = uuids
            return r_id, r_payload

        dispatch()
        raw = await self._call_guarded("VIDEO_GENERATION", pid, _build_up)
        items = parse_generation_response(raw)
        media_ids = [it.id for it in items] if items else expected_uuids
        if not wait:
            return items if items else [MediaItem(id=mid, project_id=pid, media_type="pending", status="running") for mid in media_ids]
        with submitted_wait(media_ids):
            return await self.poll_media(media_ids, wait=True, poll_interval=poll_interval, timeout=timeout)

    async def _poll_detail(self, mid: str, current: MediaItem | None) -> MediaItem:
        """One detail fetch for a not-yet-ready item during a poll round.

        A missing record (not indexed yet) or a transient upstream failure (network error, 5xx)
        counts as "not ready this round", so the next round tries again. Stop signals
        (auth, quota, rate limit, risk) and every other error reach the caller immediately.
        """
        try:
            return await self.get_media(mid)
        except NotFoundError:
            pass
        except RpcError as exc:
            if not (exc.retriable and exc.error_code == ERR_UPSTREAM_ERROR):
                raise
        if current is not None:
            return current
        return MediaItem(id=mid, project_id=None, media_type="pending", status="running")

    @observe
    async def poll_media(
        self,
        media_ids: list[str],
        *,
        wait: bool = False,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        timeout: float = 600.0,
    ) -> list[MediaItem]:
        ids = [m.strip() for m in media_ids if m.strip()]
        if not ids:
            return []

        delays = poll_delays(poll_interval)
        deadline = time.monotonic() + timeout
        while True:
            raw = await self._rpc.call(RPC_POLL_STATUS, build_poll_status_req(ids))
            polled = parse_generation_response(raw)
            by_id = {it.id: it for it in polled}

            # Hydrate completed items via `as29s` if signed URL isn't populated yet
            all_settled = True
            # Stable order, except that a risk outranks any other failure in the batch.
            for mid in sorted(dict.fromkeys(ids), key=lambda m: not _is_risk(by_id.get(m))):
                it = by_id.get(mid)
                if it is None or (it.status != "failed" and not it.download_url):
                    it = await self._poll_detail(mid, it)

                if it.status == "failed":
                    by_id[mid] = it  # Include failures discovered by detail hydration.
                    requested = [m for m in dict.fromkeys(ids) if m in by_id]
                    failed = [m for m in requested if by_id[m].status == "failed"]
                    completed = [m for m in requested if by_id[m].download_url]
                    details = {
                        "settled_media_ids": [m for m in requested if m in failed or m in completed],
                        "failed_media_ids": failed,
                        "completed_media_ids": completed,
                    }
                    err_txt = it.error_message or "upstream failure"
                    low_err = err_txt.lower()
                    if _is_risk(it):
                        raise RiskChallengedError(
                            f"Google Flow anti-automation risk challenge triggered while generating {mid}. "
                            "Stop automated calls immediately; do not auto-retry.", details=details
                        )
                    if any(
                        k in low_err
                        for k in (
                            "concurrent_limit",
                            "requests_throttled",
                            "rate_limit",
                            "too_much_traffic",
                        )
                    ):
                        raise RateLimitedError(
                            f"Rate or concurrency limit reached while generating {mid}.", details=details
                        )
                    if any(k in low_err for k in ("credit", "quota", "insufficient", "balance")):
                        raise QuotaExceededError(
                            f"Quota or credits exhausted while generating {mid}.", details=details
                        )
                    if any(
                        k in low_err
                        for k in (
                            "policy",
                            "safety",
                            "violat",
                            "prohibited",
                            "blocked",
                            "unsafe",
                            "danger_filter",
                            "sexual",
                            "minor",
                            "prominent_people",
                            "non_english_prompt",
                        )
                    ):
                        raise ValidationError(
                            f"Prompt or media blocked by Google Flow policy for {mid}.", details=details
                        )
                    raise GenerationError(f"Generation failed for media {mid}.", details=details)
                if not it.download_url:
                    all_settled = False
                by_id[mid] = it

            if not wait or all_settled:
                return [by_id[mid] for mid in ids]

            if time.monotonic() >= deadline:
                raise GenerationError(
                    f"Timed out after {timeout:.0f}s waiting for media {', '.join(ids)} to complete."
                )
            await asyncio.sleep(min(next(delays), max(0.0, deadline - time.monotonic())))
