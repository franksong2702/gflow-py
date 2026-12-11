"""Async image poll (iFxMud), sync image upscale (SPrCad) and layer decomposition (b7qELb)."""

from __future__ import annotations

import base64
import re
import struct
import uuid
from typing import Any

from ..exceptions import GenerationError, ValidationError
from ..types import (
    DecomposedLayer,
    MediaItem,
)
from .common import _safe_get, build_client_context
from .rpc_ids import (
    RPC_DECOMPOSE_IMAGE_LAYERS,
    RPC_POLL_IMAGE_STATUS,
    RPC_UPSAMPLE_IMAGE_SYNC,
)

# ── Async Image Poll (`iFxMud`), Sync Image Upscale (`SPrCad`), Layer Split (`b7qELb`) ──

IMAGE_UPSCALE_SCALES: dict[str, int] = {
    "2k": 1,
    "4k": 2,
}
IMAGE_UPSCALE_MIN_LONG_EDGE: dict[str, int] = {
    "2k": 2000,
    "4k": 3000,
}

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def build_poll_image_status_req(workflow_ids: list[str]) -> tuple[str, list[Any]]:
    """Build an `iFxMud` async image generation status poll request."""
    cleaned = [w.strip() for w in workflow_ids if w and w.strip()]
    if not cleaned:
        raise ValidationError("At least one workflow_id is required to poll image status.")
    return RPC_POLL_IMAGE_STATUS, [cleaned]


def parse_poll_image_status_resp(raw: Any, project_id: str | None = None) -> list[MediaItem]:
    """Tolerantly parse `iFxMud` async image status frames into `MediaItem`s.

    Finished frames carry a signed `lh3.googleusercontent.com/asb/...` or `flow-content.google/...`
    URL along with `[workflow_id, project_id, media_id]` and optional `[width, height]`.
    Running frames carry no URL yet and are returned with `status="running"`.
    """
    if not isinstance(raw, list):
        return []

    frames = raw[0] if raw and isinstance(raw[0], list) else raw
    if not isinstance(frames, list):
        return []

    out: list[MediaItem] = []
    seen: set[str] = set()
    for entry in frames:
        if not isinstance(entry, list):
            continue
        urls: list[str] = []
        uuids: list[str] = []
        dims: tuple[int, int] | None = None

        def _walk(node: Any) -> None:
            nonlocal dims
            if isinstance(node, str):
                if node.startswith("https://") and (
                    "lh3.googleusercontent.com/" in node or "flow-content.google/" in node
                ):
                    urls.append(node)
                elif _UUID_RE.match(node):
                    uuids.append(node)
            elif isinstance(node, list):
                if (
                    dims is None
                    and len(node) == 2
                    and type(node[0]) is int
                    and type(node[1]) is int
                    and 128 <= node[0] <= 16384
                    and 128 <= node[1] <= 16384
                ):
                    dims = (node[0], node[1])
                for child in node:
                    _walk(child)

        _walk(entry)
        if not uuids and not urls:
            continue
        wf_id = uuids[0] if len(uuids) >= 1 else None
        proj_id = (uuids[1] if len(uuids) >= 3 else project_id) or project_id
        mid = uuids[2] if len(uuids) >= 3 else (uuids[-1] if uuids else f"img-{len(out)}")
        if mid in seen:
            continue
        seen.add(mid)
        img_url = urls[0] if urls else None
        out.append(
            MediaItem(
                id=mid,
                project_id=proj_id,
                workflow_id=wf_id,
                media_type="image",
                status="completed" if img_url else "running",
                image_url=img_url,
                width=dims[0] if dims else None,
                height=dims[1] if dims else None,
                dimensions_source="reported" if dims else None,
            )
        )
    return out


def build_upsample_image_sync_req(
    project_id: str,
    media_id: str,
    *,
    scale: str = "2k",
    recaptcha_token: str | None = None,
) -> tuple[str, list[Any]]:
    """Build a synchronous `SPrCad` image upscale request (`[media_id, 1|2, clientContext]`)."""
    norm_scale = scale.strip().lower()
    if norm_scale not in IMAGE_UPSCALE_SCALES:
        raise ValidationError(f"Unsupported image upscale scale {scale!r}. Use '2k' or '4k'.")
    if not media_id or not media_id.strip():
        raise ValidationError("media_id is required for image upscale.")
    ctx = build_client_context(project_id, recaptcha_token=recaptcha_token)
    return RPC_UPSAMPLE_IMAGE_SYNC, [media_id.strip(), IMAGE_UPSCALE_SCALES[norm_scale], ctx]


def _probe_image_dimensions(data: bytes) -> tuple[int, int] | None:
    """Minimal stdlib PNG/JPEG dimension reader for upscale verification."""
    # PNG: 8-byte signature + IHDR chunk (width, height at bytes 16..24)
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", data[16:24])
        return (w, h)
    # JPEG: scan SOF0..SOF3 / SOF5..SOF7 / SOF9..SOF11 / SOF13..SOF15 markers
    if len(data) >= 4 and data[:2] == b"\xff\xd8":
        i = 2
        n = len(data)
        while i + 4 <= n:
            if data[i] != 0xFF:
                break
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if i + 2 > n:
                break
            seg_len = struct.unpack(">H", data[i : i + 2])[0]
            if seg_len < 2 or i + seg_len > n:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if i + 7 <= n:
                    h, w = struct.unpack(">HH", data[i + 3 : i + 7])
                    return (w, h)
                break
            i += seg_len
    return None


def parse_upsample_image_sync_resp(raw: Any, *, scale: str = "2k") -> tuple[bytes, str]:
    """Decode a synchronous `SPrCad` response (`[[metadata], "<base64 JPEG>"]`) and verify dimensions."""
    norm_scale = scale.strip().lower()
    b64_candidate: str | None = None
    if isinstance(raw, list) and len(raw) >= 2 and isinstance(raw[1], str) and len(raw[1]) >= 24:
        b64_candidate = raw[1]
    else:
        def _find_b64(node: Any) -> str | None:
            if isinstance(node, str) and len(node) > 1000 and not node.startswith("http"):
                return node
            if isinstance(node, list):
                for child in node:
                    hit = _find_b64(child)
                    if hit is not None:
                        return hit
            return None
        b64_candidate = _find_b64(raw)

    if not b64_candidate:
        raise GenerationError(
            "SPrCad returned no upscaled image payload.",
            charged="no" if norm_scale == "2k" else "maybe",
            next_action="retry" if norm_scale == "2k" else "reconcile",
        )
    if b64_candidate.startswith("data:") and "," in b64_candidate:
        b64_candidate = b64_candidate.split(",", 1)[1]
    try:
        data = base64.b64decode(b64_candidate, validate=False)
    except Exception as exc:
        raise GenerationError(
            f"Failed to decode SPrCad base64 image: {exc}",
            charged="no" if norm_scale == "2k" else "maybe",
            next_action="retry" if norm_scale == "2k" else "reconcile",
        ) from exc

    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        ext = ".png"
    elif data.startswith(b"\xff\xd8"):
        ext = ".jpg"
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        ext = ".webp"
    else:
        raise GenerationError(
            "SPrCad payload is not a recognized image format (JPEG/PNG/WebP).",
            charged="no" if norm_scale == "2k" else "maybe",
            next_action="retry" if norm_scale == "2k" else "reconcile",
        )

    dims = _probe_image_dimensions(data)
    min_edge = IMAGE_UPSCALE_MIN_LONG_EDGE.get(norm_scale, 2000)
    if dims is not None and max(dims) < min_edge:
        raise GenerationError(
            f"SPrCad returned {dims[0]}x{dims[1]} image, smaller than expected {norm_scale.upper()} (>= {min_edge}px).",
            charged="no" if norm_scale == "2k" else "maybe",
            next_action="retry" if norm_scale == "2k" else "reconcile",
        )
    return data, ext


def build_decompose_image_layers_req(
    project_id: str,
    media_id: str,
    *,
    prompt: str | None = None,
    collection_id: str | None = None,
    recaptcha_token: str | None = None,
) -> tuple[str, list[Any]]:
    """Build a `b7qELb` image layer decomposition request (0 Veo credits, paid Google AI plan)."""
    if not media_id or not media_id.strip():
        raise ValidationError("media_id is required for image layer decomposition.")
    ctx = build_client_context(
        project_id,
        recaptcha_token=recaptcha_token,
        workflow_id=collection_id,  # slot 7 (field 8) holds collection_id for b7qELb
    )
    payload: list[Any] = [media_id.strip(), prompt, ctx, None, str(uuid.uuid4())]
    return RPC_DECOMPOSE_IMAGE_LAYERS, payload


def parse_decompose_image_layers_resp(raw: Any) -> list[DecomposedLayer]:
    """Parse `b7qELb` response into a list of `DecomposedLayer` items."""
    if not isinstance(raw, list) or not raw:
        return []
    rows = raw[0] if isinstance(raw[0], list) else None
    if not rows:
        return []
    layers: list[DecomposedLayer] = []
    for idx, row in enumerate(rows):
        if not isinstance(row, list):
            continue
        mid = _safe_get(row, 0)
        wf_id = _safe_get(row, 2)
        if not isinstance(mid, str) or not mid or not isinstance(wf_id, str) or not wf_id:
            continue
        meta = _safe_get(row, 6)
        mime: str | None = None
        w: int | None = None
        h: int | None = None
        if isinstance(meta, list):
            m0 = _safe_get(meta, 0)
            if isinstance(m0, list):
                cand = _safe_get(m0, 18)
                if isinstance(cand, str) and cand:
                    mime = cand
            dims = _safe_get(meta, 2)
            if (
                isinstance(dims, list)
                and len(dims) >= 2
                and type(dims[0]) is int
                and type(dims[1]) is int
            ):
                w, h = dims[0], dims[1]
        layers.append(
            DecomposedLayer(
                index=idx,
                media_id=mid,
                workflow_id=wf_id,
                mime_type=mime or ("image/jpeg" if idx == 0 else "image/png"),
                width=w,
                height=h,
            )
        )
    return layers
