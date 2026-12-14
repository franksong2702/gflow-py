"""Aspect-ratio, resolution and model-key resolvers."""

from __future__ import annotations

import re

from .. import _model_policy as defaults
from ..exceptions import ValidationError, VideoShapeError

# ── Aspect Ratio & Resolution Encoders ───────────────────────────────────────

IMAGE_ASPECT_RATIOS: dict[str, int] = {
    "1:1": 1,
    "square": 1,
    "9:16": 2,
    "portrait": 2,
    "16:9": 3,
    "landscape": 3,
    "3:4": 4,
    "4:3": 5,
    "2:3": 6,
    "3:2": 7,
    "4:5": 8,
    "5:4": 9,
    "21:9": 10,
}

VIDEO_ASPECT_RATIOS: dict[str, int] = {
    "1:1": 0,
    "square": 0,
    "9:16": 1,
    "portrait": 1,
    "16:9": 2,
    "landscape": 2,
}

SCENE_ASPECT_RATIOS: dict[str, int] = {
    "9:16": 1,
    "portrait": 1,
    "16:9": 2,
    "landscape": 2,
    "1:1": 2,
}

VIDEO_RESOLUTIONS: dict[str, int] = {
    "360p": 4,
    "720p": 1,
    "1080p": 2,
    "4k": 3,
}


def resolve_image_aspect(aspect_ratio: str) -> int:
    key = aspect_ratio.strip().lower()
    if key not in IMAGE_ASPECT_RATIOS:
        raise ValidationError(
            f"Unsupported image aspect ratio {aspect_ratio!r}. Choose from: "
            "16:9, 9:16, 1:1, 4:3, 3:4, 3:2, 2:3, 5:4, 4:5, 21:9."
        )
    return IMAGE_ASPECT_RATIOS[key]


def resolve_video_aspect(aspect_ratio: str) -> tuple[int, bool]:
    key = aspect_ratio.strip().lower()
    if key not in VIDEO_ASPECT_RATIOS:
        raise ValidationError(
            f"Unsupported video aspect ratio {aspect_ratio!r}. Choose from: 16:9, 9:16, 1:1."
        )
    code = VIDEO_ASPECT_RATIOS[key]
    return code, (code == 1)


def resolve_scene_aspect(aspect_ratio: str) -> int:
    key = aspect_ratio.strip().lower()
    if key not in SCENE_ASPECT_RATIOS:
        raise ValidationError(
            f"Unsupported scene aspect ratio {aspect_ratio!r}. Choose from: 16:9, 9:16."
        )
    return SCENE_ASPECT_RATIOS[key]


def resolve_video_resolution(resolution: str) -> int:
    key = resolution.strip().lower()
    if key not in VIDEO_RESOLUTIONS:
        raise ValidationError(
            f"Unsupported video resolution {resolution!r}. Choose from: 720p, 1080p, 4k, 360p."
        )
    return VIDEO_RESOLUTIONS[key]


# ── Model Key Resolvers ──────────────────────────────────────────────────────

IMAGE_MODEL_ALIASES: dict[str, str] = {
    "3": "BELUGA_THINKING_MED",
    "nano-banana-3": "BELUGA_THINKING_MED",
    "nano_banana_3": "BELUGA_THINKING_MED",
    "nanobanana3": "BELUGA_THINKING_MED",
    "paper-volcano": "BELUGA_THINKING_MED",
    "paper_volcano": "BELUGA_THINKING_MED",
    "beluga_thinking_med": "BELUGA_THINKING_MED",
    "pro": "GEM_PIX_2",
    "nano-banana-pro": "GEM_PIX_2",
    "nano_banana_pro": "GEM_PIX_2",
    "gem_pix_2": "GEM_PIX_2",
    "2": "BELUGA",
    "2.1": "BELUGA",
    "nano-banana-2.1": "BELUGA",
    "beluga": "BELUGA",
    "beluga_display": "BELUGA",
    "lite": "HARBOR_SEAL",
    "flash": "HARBOR_SEAL",
    "nano-banana-lite": "HARBOR_SEAL",
    "harbor_seal": "HARBOR_SEAL",
}


KNOWN_IMAGE_MODEL_KEYS: frozenset[str] = frozenset(
    {
        "BELUGA_THINKING_MED",
        "BELUGA",
        "GEM_PIX_2",
        "GEM_PIX_2_UPSAMPLE_2K",
        "GEM_PIX_2_UPSAMPLE_4K",
        "UPSAMPLER_E",
        "HARBOR_SEAL",
        "NARWHAL",
        "GEM_PIX",
        "IMAGEN_3_5",
    }
)

OMNI_VIDEO_ALIASES: frozenset[str] = frozenset(
    {
        "omni",
        "default",
        "",
        "omni-1.2",
        "omni-1.2-flash",
        "omni flash 1.2",
        "omni flash1.2",
        "omni_flash_1_2",
        "omni_1_2",
        "omni1.2",
        "omni-flash",
        "omni_flash",
    }
)

_RAW_MACARON_RE = re.compile(
    r"^macaron_cookie_(?:(?:t2v|i2v|i2v_fl|r2v|extend)_([3-9]|1[0-5])s|edit(?:_entry)?)"
    r"(?:(?:_360p)?(?:_portrait|_landscape)?|(?:_portrait|_landscape)?(?:_360p)?)$"
)


def _omni_oriented_key(
    base_key: str,
    *,
    is_portrait: bool,
    is_360p: bool = False,
    extra_valid_keys: set[str] | frozenset[str] | None,
) -> str:
    """Pick the orientation- and resolution-specific Omni (``macaron_cookie_*``) model key.

    Landscape 720p keeps the bare base key (unchanged wire behaviour, no ``_landscape`` suffix).
    Portrait 720p prefers ``<base>_portrait`` when listed (or offline).
    360p prefers ``<base>_360p`` (matching Google Flow's live ``HTrJv`` catalog).
    """
    if is_360p:
        key_360 = f"{base_key}_360p"
        if extra_valid_keys is None:
            return key_360
        candidates = (
            (f"{base_key}_portrait_360p", f"{base_key}_360p_portrait", key_360)
            if is_portrait
            else (key_360,)
        )
        for cand in candidates:
            if cand in extra_valid_keys:
                return cand
        return key_360
    if not is_portrait:
        return base_key
    portrait_key = f"{base_key}_portrait"
    if extra_valid_keys is None:
        return portrait_key
    return portrait_key if portrait_key in extra_valid_keys else base_key


def resolve_image_model_key(
    model: str,
    *,
    extra_valid_keys: set[str] | frozenset[str] | None = None,
) -> str:
    cleaned = model.strip()
    if not cleaned:
        raise ValidationError("Image model must not be empty.")
    alias = IMAGE_MODEL_ALIASES.get(cleaned.lower())
    if alias is not None:
        return alias
    upper = cleaned.upper()
    if upper in KNOWN_IMAGE_MODEL_KEYS:
        return upper
    if extra_valid_keys and (cleaned in extra_valid_keys or upper in extra_valid_keys):
        return upper if upper in extra_valid_keys else cleaned
    raise ValidationError(
        f"Unsupported image model {model!r}. Valid options: '3' (BELUGA_THINKING_MED, Nano Banana 3), "
        "'pro' (GEM_PIX_2), '2' / '2.1' (BELUGA), 'lite' (HARBOR_SEAL), "
        "or a valid key from flow_list_models(kind='image')."
    )


def video_generation_mode(*, start: bool, end: bool, references: bool) -> str:
    """Select a generation layout without silently discarding supplied inputs."""
    if end and not start:
        raise ValidationError("end_frame_media_id requires start_frame_media_id.")
    if start and references:
        raise ValidationError("Choose either start/end frames or reference images, not both.")
    if end:
        return "START_END_FRAMES"
    if start:
        return "START_FRAME"
    return "REFERENCES" if references else "TEXT"


LITE_KEYS = frozenset({"veo_3_1_t2v_lite", "veo_3_1_i2v_lite", "veo_3_1_interpolation_lite", "veo_3_1_r2v_lite"})


def resolve_video_model_key(
    model: str,
    *,
    mode: str,
    is_portrait: bool = False,
    duration_seconds: int | None = None,
    resolution: str = "720p",
    service_tier: int | None = None,
    extra_valid_keys: set[str] | frozenset[str] | None = None,
) -> tuple[str, bool]:
    """Resolve friendly model alias -> `(videoModelKey, is_experimental_omni)`.

    Modes: ``TEXT``, ``START_FRAME``, ``START_END_FRAMES``, ``REFERENCES``, ``EXTEND_VIDEO``, ``EDIT_VIDEO``, ``UPSAMPLE_VIDEO``.
    Raises :class:`ValidationError` (`error_code="INVALID_INPUT"`) if ``model`` is unknown.
    """
    raw = model.strip()
    low = raw.lower()
    if duration_seconds is None:
        duration_seconds = defaults.EXTENSION_SECONDS if mode == "EXTEND_VIDEO" else defaults.generation_seconds(model)
    is_360p = resolution.strip().lower() == "360p"

    if mode == "UPSAMPLE_VIDEO":
        if low in ("4k", "veo_3_1_upsampler_4k"):
            return "veo_3_1_upsampler_4k", False
        if low in ("720p", "omni_upsampler_360p"):
            return "omni_upsampler_360p", False
        if low in ("1080p", "veo_3_1_upsampler_1080p", "fast", "omni", "default", ""):
            return "veo_3_1_upsampler_1080p", False
        if extra_valid_keys and raw in extra_valid_keys and "upsampler" in low:
            return raw, False
        raise ValidationError(
            f"Unsupported upsample target/model {model!r}. Choose from: '1080p', '4k'."
        )

    if low in OMNI_VIDEO_ALIASES:
        if mode == "EDIT_VIDEO":
            primary_base = "macaron_cookie_edit_entry" if service_tier == 1 else "macaron_cookie_edit"
            fallback_base = "macaron_cookie_edit" if service_tier == 1 else "macaron_cookie_edit_entry"
            preferred = f"{primary_base}_360p" if is_360p else primary_base
            if extra_valid_keys is None or preferred in extra_valid_keys:
                return preferred, False
            candidates = (
                (f"{fallback_base}_360p",)
                if is_360p
                else (fallback_base, primary_base)
            )
            for cand in candidates:
                if cand in extra_valid_keys:
                    return cand, False
            return preferred, False

        if mode in ("START_END_FRAMES", "EXTEND_VIDEO"):
            if isinstance(duration_seconds, bool) or not isinstance(duration_seconds, int) or not 3 <= duration_seconds <= 10:
                raise ValidationError(
                    f"Omni 1.2 Flash {mode} duration_seconds must be an integer between 3 and 10 "
                    f"(got {duration_seconds!r})."
                )
            if mode == "START_END_FRAMES":
                base_key = f"macaron_cookie_i2v_fl_{duration_seconds}s"
            else:
                base_key = f"macaron_cookie_extend_{duration_seconds}s"
            return (
                _omni_oriented_key(
                    base_key,
                    is_portrait=is_portrait,
                    is_360p=is_360p,
                    extra_valid_keys=extra_valid_keys,
                ),
                False,
            )

        if isinstance(duration_seconds, bool) or not isinstance(duration_seconds, int) or not 3 <= duration_seconds <= 15:
            raise ValidationError(
                f"Omni 1.2 Flash {mode} duration_seconds must be an integer between 3 and 15 "
                f"(got {duration_seconds!r})."
            )
        if mode == "START_FRAME":
            base_key = f"macaron_cookie_i2v_{duration_seconds}s"
        elif mode == "REFERENCES":
            base_key = f"macaron_cookie_r2v_{duration_seconds}s"
        else:
            base_key = f"macaron_cookie_t2v_{duration_seconds}s"
        return (
            _omni_oriented_key(
                base_key,
                is_portrait=is_portrait,
                is_360p=is_360p,
                extra_valid_keys=extra_valid_keys,
            ),
            False,
        )

    tier: str | None = None
    if low in ("quality", "pro", "veo-3.1-quality", "veo_3_1_quality"):
        tier = "quality"
    elif low in ("lite", "veo-3.1-lite", "veo_3_1_lite"):
        tier = "lite"
    elif low in ("fast", "veo-3.1-fast", "veo_3_1_fast"):
        tier = "fast"

    if (tier == "lite" or low in LITE_KEYS) and duration_seconds != 8:
        reason = ("Lite ingredients require 8s." if mode == "REFERENCES"
                  else "Only the 8s Lite request layout is verified in this client.")
        raise VideoShapeError(f"Cannot encode duration_seconds={duration_seconds!r}. {reason}")

    if tier is None:
        # Caller passed a raw model key rather than a friendly alias: validate strictly.
        if extra_valid_keys is not None:
            if raw in extra_valid_keys:
                is_exp = low.startswith("abra_") and mode != "EDIT_VIDEO"
                return raw, is_exp
            raise ValidationError(
                f"Unsupported video model {model!r}. Valid aliases: 'omni' (Omni 1.2 Flash), "
                "'fast', 'quality', 'lite' (Veo 3.1), or a model key from flow_list_models(kind='video')."
            )

        # Offline / unit-test fallback when live model catalog has not been fetched:
        if _RAW_MACARON_RE.match(low):
            return raw, False
        if low.startswith(("veo_3_1_", "veo_3_0_", "veo_2_", "omni_upsampler")):
            return raw, False
        if low.startswith("abra_"):
            return raw, (mode != "EDIT_VIDEO")
        raise ValidationError(
            f"Unsupported video model {model!r}. Valid aliases: 'omni' (Omni 1.2 Flash), "
            "'fast', 'quality', 'lite' (Veo 3.1), or a model key from flow_list_models(kind='video')."
        )

    if mode == "EDIT_VIDEO":
        raise ValidationError(
            f"Video editing (EDIT_VIDEO) is only supported by Omni models, not Veo tier {model!r}. "
            "Use model='omni' (Omni 1.2 Flash) or a raw edit model key such as 'macaron_cookie_edit' / 'abra_edit'."
        )

    # The current Veo layouts do not encode a duration override. Preserve the
    # historical default until a verified mapping exists for shorter clips.
    if duration_seconds != 8:
        raise ValidationError(
            f"gflow cannot encode duration_seconds={duration_seconds!r} for {model!r}. "
            "Use the default (8) or choose model='omni' for a custom duration."
        )

    if mode == "START_END_FRAMES":
        if tier == "lite":
            return "veo_3_1_interpolation_lite", False
        if tier == "quality":
            return ("veo_3_1_i2v_s_portrait_fl" if is_portrait else "veo_3_1_i2v_s_fl"), False
        return (
            "veo_3_1_i2v_s_fast_portrait_ultra_fl"
            if is_portrait
            else "veo_3_1_i2v_s_fast_ultra_fl"
        ), False

    if mode == "EXTEND_VIDEO":
        if tier == "lite":
            # Google lists "Extend videos" under "Unsupported features in Veo 3.1 - Lite":
            # https://support.google.com/flow/answer/16352836 (checked 2026-12-11).
            raise ValidationError("Veo Lite does not support extension. Choose model='omni'.")
        if tier == "quality":
            return ("veo_3_1_extend_portrait" if is_portrait else "veo_3_1_extend_landscape"), False
        return (
            "veo_3_1_extend_fast_portrait_ultra"
            if is_portrait
            else "veo_3_1_extend_fast_landscape_ultra"
        ), False

    if mode == "REFERENCES":
        if tier == "lite":
            return "veo_3_1_r2v_lite", False
        return (
            "veo_3_1_r2v_fast_portrait_ultra" if is_portrait else "veo_3_1_r2v_fast_landscape_ultra"
        ), False

    if mode == "START_FRAME":
        if tier == "lite":
            return "veo_3_1_i2v_lite", False
        if tier == "quality":
            return ("veo_3_1_i2v_s_portrait" if is_portrait else "veo_3_1_i2v_s"), False
        return (
            "veo_3_1_i2v_s_fast_portrait_ultra" if is_portrait else "veo_3_1_i2v_s_fast_ultra"
        ), False

    # Default: TEXT
    if tier == "lite":
        return "veo_3_1_t2v_lite", False
    if tier == "quality":
        return ("veo_3_1_t2v_portrait" if is_portrait else "veo_3_1_t2v"), False
    return (
        "veo_3_1_t2v_fast_portrait_ultra" if is_portrait else "veo_3_1_t2v_fast_ultra"
    ), False
