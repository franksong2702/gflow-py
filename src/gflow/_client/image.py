"""Nano Banana image generation, async image polling, upscale and layer split."""

from __future__ import annotations

from .. import _model_policy as defaults
from .._polling import DEFAULT_POLL_INTERVAL, poll_delays

import asyncio
import time
from pathlib import Path
from typing import Any

from .._observe import observe, dispatch
from .._proto import (
    build_decompose_image_layers_req,
    build_generate_image_req,
    build_poll_image_status_req,
    build_upsample_image_sync_req,
    parse_decompose_image_layers_resp,
    parse_generation_response,
    parse_poll_image_status_resp,
    parse_upsample_image_sync_resp,
)

from ..exceptions import (
    AuthError,
    GenerationError, QuotaExceededError, RateLimitedError, RiskChallengedError,
)
from .._validate import RetiredImageModel, check_image_lifecycle, check_image_request
from ..types import (
    DecomposedLayer,
    MediaItem,
)


from ._base import ClientBase


class _ImageMixin(ClientBase):
    # ── Image Generation (Nano Banana 3 / Pro / 2.1 / Lite) ──────────────────

    @observe
    async def generate_image(
        self,
        project_id: str | None,
        prompt: str,
        *,
        model: str = defaults.IMAGE,
        aspect_ratio: str = "16:9",
        count: int = 1,
        references: list[str | Path] | None = None,
        base_image: str | Path | None = None,
        seed: int | None = None,
        async_mode: bool = False,
        wait: bool = True,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        timeout: float = 180.0,
        max_credits: int | None = None,
    ) -> list[MediaItem]:
        check_image_lifecycle(model)
        model_key = check_image_request(
            model,
            aspect_ratio=aspect_ratio,
            count=count,
            n_references=len(references or []),
            valid_keys=await self._get_valid_model_keys("image"),
        )
        await self._enforce_credit_budget(model_key, kind="image", count=count, max_credits=max_credits)

        pid = await self.resolve_project_id(project_id)
        ref_ids = [await self._ensure_media_id(pid, r) for r in (references or [])]
        base_id = await self._ensure_media_id(pid, base_image) if base_image else None

        dispatch()
        raw = await self._call_guarded(
            "IMAGE_GENERATION",
            pid,
            lambda tok: build_generate_image_req(
                pid,
                prompt,
                model_key=model_key,
                aspect_ratio=aspect_ratio,
                count=count,
                reference_media_ids=ref_ids,
                base_image_media_id=base_id,
                recaptcha_token=tok,
                seed=seed,
                async_mode=async_mode,
            ),
        )
        items = parse_poll_image_status_resp(raw, project_id=pid) if async_mode else parse_generation_response(raw)
        if not items:
            raise GenerationError(f"Image generation returned no items: {raw}")

        if not wait:
            return items

        if async_mode:
            wf_ids = [it.workflow_id or it.id for it in items]
            return await self.poll_image_status(
                wf_ids,
                project_id=pid,
                wait=True,
                poll_interval=poll_interval,
                timeout=timeout,
            )

        return await self.poll_media(
            [it.id for it in items],
            wait=True,
            poll_interval=poll_interval,
            timeout=timeout,
        )

    @observe
    async def poll_image_status(
        self,
        workflow_ids: list[str],
        *,
        project_id: str | None = None,
        wait: bool = False,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        timeout: float = 180.0,
    ) -> list[MediaItem]:
        """Poll async image generation status via `iFxMud` (used after `Z9cAtf` submit)."""
        delays = poll_delays(poll_interval)
        deadline = time.monotonic() + timeout
        rpc_id, payload = build_poll_image_status_req(workflow_ids)
        while True:
            raw = await self._rpc.call(rpc_id, payload)
            items = parse_poll_image_status_resp(raw, project_id=project_id)
            if not wait or (items and all(it.status == "completed" and it.image_url for it in items)):
                return items
            if time.monotonic() >= deadline:
                raise GenerationError(
                    f"Timed out after {timeout:.0f}s polling async image workflows: {workflow_ids}",
                    charged="no",
                    next_action="reconcile",
                )
            await asyncio.sleep(min(next(delays), max(0.0, deadline - time.monotonic())))

    @observe
    async def upsample_image(
        self,
        project_id: str | None,
        media_id: str,
        *,
        scale: str = "2k",
        output_path: str | Path | None = None,
        max_credits: int | None = None,
    ) -> dict[str, Any]:
        """Synchronously upscale an image to 2K (0 Veo credits) or 4K via `SPrCad`."""
        if defaults.pro_retired():
            source = await self.get_media(media_id)
            if source.model_key == "GEM_PIX_2":
                raise RetiredImageModel(
                    f"Nano Banana Pro retired on {defaults.NB_PRO_RETIREMENT} UTC. "
                    "Images generated by Pro can still be downloaded, but cannot be upscaled."
                )
        norm_scale = scale.strip().lower()
        known_cost = 0 if norm_scale in ("2k", "2048") else None
        await self._enforce_credit_budget(
            f"image_upsample_{norm_scale}",
            count=1,
            max_credits=max_credits,
            known_unit_cost=known_cost,
        )
        pid = await self.resolve_project_id(project_id)
        dispatch()
        raw = await self._call_guarded(
            "IMAGE_GENERATION",
            pid,
            lambda tok: build_upsample_image_sync_req(
                pid,
                media_id,
                scale=norm_scale,
                recaptcha_token=tok,
            ),
        )
        data, ext = parse_upsample_image_sync_resp(raw, scale=norm_scale)
        saved_path: Path | None = None
        if output_path is not None:
            dest = Path(output_path)
            if dest.is_dir():
                dest = dest / f"{media_id}_{norm_scale}{ext}"
            elif not dest.suffix:
                dest = dest.with_suffix(ext)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            saved_path = dest
        return {
            "media_id": media_id.strip(),
            "project_id": pid,
            "scale": norm_scale,
            "ext": ext,
            "bytes": len(data),
            "data": data,
            "saved_path": str(saved_path) if saved_path else None,
        }

    @observe
    async def decompose_image_layers(
        self,
        project_id: str | None,
        media_id: str,
        *,
        prompt: str | None = None,
        collection_id: str | None = None,
        resolve_urls: bool = True,
    ) -> list[DecomposedLayer]:
        """Split one image into full-canvas raster layers (`b7qELb`, 0 Veo credits, paid Google AI plan)."""
        pid = await self.resolve_project_id(project_id)
        mid = await self._ensure_media_id(pid, media_id)
        dispatch()
        raw = await self._call_guarded(
            "IMAGE_GENERATION",
            pid,
            lambda tok: build_decompose_image_layers_req(
                pid,
                mid,
                prompt=prompt,
                collection_id=collection_id,
                recaptcha_token=tok,
            ),
        )
        layers = parse_decompose_image_layers_resp(raw)
        if not layers:
            raise GenerationError(
                f"Image layer decomposition (b7qELb) returned no layers for {mid}.",
                charged="no",
                next_action="reconcile",
            )
        if not resolve_urls:
            return layers
        enriched: list[DecomposedLayer] = []
        for layer in layers:
            dl_url = layer.download_url
            try:
                item = await self.get_media(layer.media_id)
                if item and item.download_url:
                    dl_url = item.download_url
            except (AuthError, QuotaExceededError, RateLimitedError, RiskChallengedError) as exc:
                # Layers already exist. Preserve their IDs instead of inviting another submission.
                exc.details["layer_media_ids"] = [row.media_id for row in layers]
                exc.retriable = False
                if not isinstance(exc, AuthError):
                    exc.next_action = "wait"
                raise
            except Exception:
                pass
            enriched.append(
                DecomposedLayer(
                    index=layer.index,
                    media_id=layer.media_id,
                    workflow_id=layer.workflow_id,
                    mime_type=layer.mime_type,
                    width=layer.width,
                    height=layer.height,
                    download_url=dl_url,
                )
            )
        return enriched
