"""Pure request validation shared by the SDK, CLI batch, MCP tools and preflight.

Everything here is side-effect free: no network, browser, upload or credit spend. The SDK
calls these checks right before submitting, and ``gflow.preflight`` calls the same functions
to plan a whole batch up front, so the two can never disagree about what is accepted.
"""

from __future__ import annotations

import math
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from . import _model_policy
from ._proto import (
    IMAGE_MODEL_ALIASES,
    resolve_image_aspect,
    resolve_image_model_key,
    resolve_video_aspect,
    resolve_video_model_key,
    resolve_video_resolution,
    video_generation_mode,
)
from .exceptions import ValidationError, VideoShapeError

MAX_COUNT = 4
MAX_REFERENCES = 3
MAX_NB3_REFERENCES = 14
MIN_EDIT_VIDEO_SECONDS = 3.0
MAX_EDIT_VIDEO_SECONDS = 15.0


@dataclass(frozen=True)
class VideoPlan:
    """What a video request resolves to before anything is uploaded or submitted."""

    mode: str
    model_key: str
    is_portrait: bool
    requires_paid: bool = False


def omni_paid(service_tier: int | None, paygate_tier: int | None) -> bool:
    """Allow only a tier pair observed with a selectable 15s duration."""
    return (type(service_tier) is int and type(paygate_tier) is int
            and (service_tier, paygate_tier) == (1, 2))


def extension_eligibility(paid: bool, status: str) -> str:
    """An enabled key alone cannot prove a subscription. Unmapped tiers stay unknown."""
    if status in {"disabled", "not_listed"}:
        return "ineligible"
    return "confirmed" if paid and status == "enabled" else "unknown"


EXTENSION_REQUIREMENT = "Omni Extend requires a verified subscription and an enabled extension key."


def omni_limit(paid: bool, model_key: str) -> int:
    """Only the recognized subscription tier can authorize a longer clip."""
    if "edit_entry" in model_key.lower() or not paid:
        return 10
    return 15


def check_long_omni(paid: bool, model_key: str) -> None:
    if omni_limit(paid, model_key) == 10:
        reason = "Unverified plan"
        if "edit_entry" in model_key.lower():
            reason = "Entry model"
        raise ValidationError(
            f"{reason}: maximum 10s for Omni. Choose 3–10s or verify a paid plan for 11–15s."
        )


_OMNI_MODES = {"TEXT": "t2v", "START_FRAME": "i2v", "START_END_FRAMES": "i2v_fl",
               "REFERENCES": "r2v", "EXTEND_VIDEO": "extend", "EDIT_VIDEO": "edit"}


def _check_delivery(key: str, resolution: str, mode: str, portrait: bool | None) -> None:
    size = resolution.strip().lower()
    low = key.lower()
    if size in {"1080p", "4k"}:
        raise VideoShapeError("Generate at a native resolution first. Request a separate, potentially paid upscale.")
    if size == "360p" and not low.startswith("macaron_cookie_"):
        raise VideoShapeError("Only Omni has verified 360p generation keys.")
    if ("_360p" in low) != (size == "360p"):
        raise VideoShapeError("360p requires a matching 360p model key. Check the catalog or choose 720p.")
    if "upsampler" in low:
        raise VideoShapeError("Upscale keys cannot generate or edit video.")
    if portrait is not None and ("_portrait" in low and not portrait or "_landscape" in low and portrait):
        raise VideoShapeError("Model orientation conflicts with the requested aspect ratio.")
    if mode == "EDIT_VIDEO" and low.startswith("macaron_cookie_") and not low.startswith("macaron_cookie_edit"):
        raise VideoShapeError("An edit requires an edit key.")


def _check_veo_shape(low: str, mode: str, seconds: int) -> None:
    encoded = re.search(r"_(\d+)s(?:_|$)", low)
    if encoded and int(encoded[1]) != seconds:
        raise VideoShapeError("Veo key conflicts with the requested duration.")
    if seconds != 8:
        raise VideoShapeError("Veo 3.1 keys require 8s.")
    expected = {"t2v": "TEXT", "i2v": "START_FRAME", "r2v": "REFERENCES",
                "extend": "EXTEND_VIDEO", "interpolation": "START_END_FRAMES"}.get(low.split("_")[3])
    if low.endswith("_fl"):
        expected = "START_END_FRAMES"
    if expected != mode or (mode == "EXTEND_VIDEO" and "lite" in low):
        raise VideoShapeError(f"Veo key does not match {mode}.")


def _requires_paid(model_key: str, duration: int, mode: str) -> bool:
    low = model_key.lower()
    if low.startswith("veo_3_1_"):
        _check_veo_shape(low, mode, duration)
        return False
    if not low.startswith("macaron_cookie_"):
        raise VideoShapeError("Unverified video key. Choose a supported alias for this operation.")
    if type(duration) is not int or duration < 3:
        raise ValidationError("Omni duration must be an integer of at least 3 seconds.")
    match = re.fullmatch(r"macaron_cookie_(t2v|i2v_fl|i2v|r2v|extend)_(\d+)s(?:_360p|_portrait|_landscape)*", low)
    if not match or match[1] != _OMNI_MODES[mode] or int(match[2]) != duration:
        raise VideoShapeError(f"Omni key does not match {mode} at {duration}s.")
    limit = 10 if mode in {"START_END_FRAMES", "EXTEND_VIDEO"} else 15
    if duration > limit:
        raise ValidationError(f"Omni {mode} supports at most {limit}s.")
    return mode == "EXTEND_VIDEO" or duration > 10


def check_count(count: object, *, what: str = "Video generation") -> int:
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= MAX_COUNT:
        raise ValidationError(f"{what} count must be between 1 and {MAX_COUNT}.")
    return count


def check_references(n_references: int) -> None:
    if n_references > MAX_REFERENCES:
        raise ValidationError(f"reference_media_ids supports at most {MAX_REFERENCES} reference images.")


def check_video_inputs(step: Mapping[str, Any]) -> None:
    if any(step.get(k) for k in ("image", "images", "reference_image", "image_media_id")):
        raise ValidationError("Specify the image role: use start_frame for a frame or refs for ingredients.")


def check_video_request(
    model: str,
    *,
    aspect_ratio: str,
    resolution: str,
    duration_seconds: int,
    count: int = 1,
    start: bool = False,
    end: bool = False,
    n_references: int = 0,
    mode: str | None = None,
    valid_keys: Collection[str] | None = None,
) -> VideoPlan:
    """Validate a text/frames/references video request, or an extension when ``mode="EXTEND_VIDEO"``."""
    check_count(count)
    check_references(n_references)
    _, is_portrait = resolve_video_aspect(aspect_ratio)
    resolve_video_resolution(resolution)
    if mode is None:
        mode = video_generation_mode(start=start, end=end, references=n_references > 0)
    model_key, _ = resolve_video_model_key(
        model,
        mode=mode,
        is_portrait=is_portrait,
        duration_seconds=duration_seconds,
        resolution=resolution,
        extra_valid_keys=set(valid_keys) if valid_keys is not None else None,
    )
    paid = _requires_paid(model_key, duration_seconds, mode)
    _check_delivery(model_key, resolution, mode, is_portrait)
    return VideoPlan(mode, model_key, is_portrait, paid)


def check_edit_window(start_time_seconds: float | None, end_time_seconds: float | None) -> None:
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


def check_edit_request(
    model: str,
    *,
    prompt: str,
    resolution: str,
    aspect_ratio: str | None = None,
    count: int = 1,
    fps: int = 24,
    n_references: int = 0,
    start_time_seconds: float | None = None,
    end_time_seconds: float | None = None,
    service_tier: int | None = None,
    valid_keys: Collection[str] | None = None,
) -> str:
    """Validate an Omni video edit and return the resolved model key."""
    if not prompt.strip():
        raise ValidationError("prompt must not be empty.")
    check_count(count)
    check_references(n_references)
    if isinstance(fps, bool) or fps <= 0:
        raise ValidationError("fps must be a positive integer.")
    check_edit_window(start_time_seconds, end_time_seconds)
    resolve_video_resolution(resolution)
    if aspect_ratio is not None and aspect_ratio.strip():
        resolve_video_aspect(aspect_ratio)
    model_key, _ = resolve_video_model_key(
        model,
        mode="EDIT_VIDEO",
        resolution=resolution,
        service_tier=service_tier,
        extra_valid_keys=set(valid_keys) if valid_keys is not None else None,
    )
    _check_delivery(model_key, resolution, "EDIT_VIDEO", resolve_video_aspect(aspect_ratio)[1] if aspect_ratio else None)
    if model_key.lower().startswith("veo_"):
        raise VideoShapeError("Veo keys cannot edit video.")
    return model_key


def check_image_references(model: str, n_references: int) -> None:
    """Limit reference images only. The base edit image has its own wire role."""
    if IMAGE_MODEL_ALIASES.get(model.strip().lower()) == "BELUGA_THINKING_MED" and n_references > MAX_NB3_REFERENCES:
        raise ValidationError(f"Nano Banana 3 accepts at most {MAX_NB3_REFERENCES} reference images. Reduce refs.")


def check_image_options(step: Mapping[str, Any]) -> None:
    """Reject unsupported native controls before the first side effect in a batch."""
    for field in ("resolution", "native_resolution", "style_preset"):
        if step.get(field) is not None:
            if field != "style_preset":
                raise ValidationError(
                    f"generate_image cannot send {field!r}. Native image size is not selectable. "
                    "Omit the size only if the service default is acceptable. Upscaling is a separate operation."
                )
            raise ValidationError(f"generate_image cannot send {field!r}. Remove it before submitting.")
    refs = step.get("refs", step.get("references"))
    if refs is not None and not isinstance(refs, list):
        raise ValidationError("Image refs must be a list, even for a single reference.")


class RetiredImageModel(ValidationError):
    """An existing output can be read, but a new request cannot be submitted."""


def check_image_lifecycle(model: str) -> None:
    """Gate new generation only. Old media and checkpoint IDs stay usable."""
    key = model.strip().upper()
    key = IMAGE_MODEL_ALIASES.get(key.lower(), key)
    if key in {"GEM_PIX_2", "GEM_PIX_2_UPSAMPLE_2K", "GEM_PIX_2_UPSAMPLE_4K"} and _model_policy.pro_retired():
        raise RetiredImageModel(
            f"Nano Banana Pro retired on {_model_policy.NB_PRO_RETIREMENT} UTC. "
            "Choose another model for new images. Existing results can still be downloaded."
        )


def check_image_request(
    model: str,
    *,
    aspect_ratio: str,
    count: int = 1,
    n_references: int = 0,
    valid_keys: Collection[str] | None = None,
) -> str:
    """Validate a Nano Banana image request and return the resolved model key."""
    check_count(count, what="Image generation")
    check_image_references(model, n_references)
    resolve_image_aspect(aspect_ratio)
    check_image_lifecycle(model)
    return resolve_image_model_key(model, extra_valid_keys=set(valid_keys) if valid_keys is not None else None)
