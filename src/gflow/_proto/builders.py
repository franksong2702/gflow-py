"""Request payload builders for projects, uploads, generation, polling and frames."""

from __future__ import annotations

import base64
import random
import uuid
from typing import Any

from .. import _model_policy as defaults
from ..exceptions import ValidationError
from .common import (
    build_client_context,
    build_structured_prompt,
    duration_to_pb,
    jspb_msg,
)
from .models import (
    resolve_image_aspect,
    resolve_video_aspect,
    resolve_video_model_key,
    video_generation_mode,
    resolve_video_resolution,
)
from .rpc_ids import (
    RPC_GENERATE_IMAGE,
    RPC_GENERATE_IMAGE_ASYNC,
    RPC_VIDEO_EDIT,
    RPC_VIDEO_EXPERIMENTAL,
    RPC_VIDEO_EXTEND,
    RPC_VIDEO_REFERENCES,
    RPC_VIDEO_START_END_FRAMES,
    RPC_VIDEO_START_FRAME,
    RPC_VIDEO_TEXT,
    RPC_VIDEO_UPSAMPLE,
)


def build_create_project_req(title: str) -> list[Any]:
    return jspb_msg(
        {
            1: "projects/*",
            2: jspb_msg({2: jspb_msg({1: title})}),
            3: build_client_context(),
        }
    )


def build_rename_project_req(project_id: str, new_title: str) -> list[Any]:
    return jspb_msg(
        {
            1: f"projects/{project_id}",
            2: jspb_msg({1: new_title}),
            3: [["project_title"]],
            4: build_client_context(),
        }
    )


def build_upload_image_req(
    project_id: str,
    image_bytes: bytes,
    *,
    mime_type: str = "image/png",
    file_name: str = "upload.png",
    recaptcha_token: str | None = None,
    is_hidden: bool = False,
) -> list[Any]:
    ctx = build_client_context(project_id, recaptcha_token=recaptcha_token)
    b64 = base64.b64encode(image_bytes).decode("ascii")
    wf_seed = str(uuid.uuid4())
    media_seed = str(uuid.uuid4())
    return jspb_msg(
        {
            1: ctx,
            2: b64,
            3: mime_type,
            4: True,
            8: is_hidden,
            9: file_name,
            11: wf_seed,
            12: media_seed,
            14: [1],
        }
    )


def build_generate_image_req(
    project_id: str,
    prompt: str,
    *,
    model_key: str = "BELUGA_THINKING_MED",
    aspect_ratio: str = "16:9",
    count: int = 1,
    reference_media_ids: list[str] | None = None,
    base_image_media_id: str | None = None,
    recaptcha_token: str | None = None,
    seed: int | None = None,
    async_mode: bool = False,
) -> tuple[str, list[Any]]:
    if not 1 <= count <= 4:
        raise ValidationError("Image generation count must be between 1 and 4.")
    aspect_code = resolve_image_aspect(aspect_ratio)
    ctx = build_client_context(project_id, recaptcha_token=recaptcha_token)
    ql = build_structured_prompt(prompt)

    refs: list[Any] = []
    if base_image_media_id:
        refs.append(jspb_msg({1: base_image_media_id, 5: 2}))
    for ref_id in reference_media_ids or []:
        refs.append(jspb_msg({1: ref_id, 5: 1}))

    batch_info = jspb_msg({1: str(uuid.uuid4())})
    items: list[Any] = []
    for i in range(count):
        item_seed = (seed + i) if seed is not None else random.randint(1, 2_147_483_646)
        media_uuid = str(uuid.uuid4())
        items.append(
            jspb_msg(
                {
                    3: refs if refs else [],
                    4: item_seed,
                    5: aspect_code,
                    6: model_key,
                    8: ctx,
                    9: ql,
                    14: media_uuid,
                }
            )
        )

    if async_mode:
        return RPC_GENERATE_IMAGE_ASYNC, jspb_msg({1: items, 3: ctx, 4: batch_info})
    return RPC_GENERATE_IMAGE, jspb_msg({2: items, 3: True, 4: ctx, 5: batch_info})


def _build_frame_input(media_id: str, crop: dict[str, float] | None = None) -> list[Any]:
    crop_pb = None
    if crop:
        crop_pb = jspb_msg(
            {
                1: crop.get("top", 0.0),
                2: crop.get("left", 0.0),
                3: crop.get("bottom", 1.0),
                4: crop.get("right", 1.0),
            }
        )
    return jspb_msg({2: media_id, 6: crop_pb})


def _build_dest_metadata(
    media_uuid: str,
    *,
    scene_id: str | None = None,
    workflow_id: str | None = None,
    collection_id: str | None = None,
    workflow_seed_uuid: str | None = None,
) -> list[Any]:
    return jspb_msg(
        {
            1: scene_id,
            2: None if workflow_seed_uuid else workflow_id,
            3: collection_id,
            5: media_uuid,
            6: workflow_seed_uuid,
        }
    )


def build_generate_video_req(
    project_id: str,
    prompt: str,
    *,
    model: str = defaults.VIDEO,
    aspect_ratio: str = "16:9",
    resolution: str = "720p",
    duration_seconds: int | None = None,
    count: int = 1,
    start_frame_media_id: str | None = None,
    end_frame_media_id: str | None = None,
    reference_media_ids: list[str] | None = None,
    extend_video_media_id: str | None = None,
    extend_start_frame: int | None = None,
    extend_end_frame: int | None = None,
    edit_video_media_id: str | None = None,
    edit_start_frame: int | None = None,
    edit_end_frame: int | None = None,
    edit_start_time_seconds: float | None = None,
    edit_end_time_seconds: float | None = None,
    upsample_video_media_id: str | None = None,
    scene_id: str | None = None,
    scene_position: int | None = None,
    workflow_id: str | None = None,
    recaptcha_token: str | None = None,
    seed: int | None = None,
    service_tier: int | None = None,
    valid_video_model_keys: set[str] | frozenset[str] | None = None,
) -> tuple[str, list[Any], list[str]]:
    """Build the appropriate Boq video generation RPC & payload.

    Returns ``(rpc_id, payload, expected_media_uuids)``.
    """
    if not 1 <= count <= 4:
        raise ValidationError("Video generation count must be between 1 and 4.")
    if reference_media_ids and len(reference_media_ids) > 3:
        raise ValidationError("reference_media_ids supports at most 3 reference images.")

    aspect_code, is_portrait = resolve_video_aspect(aspect_ratio)
    res_code = resolve_video_resolution(resolution)
    res_msg = jspb_msg({1: res_code}) if res_code != 1 else None

    if upsample_video_media_id:
        mode = "UPSAMPLE_VIDEO"
    elif edit_video_media_id:
        mode = "EDIT_VIDEO"
    elif extend_video_media_id:
        mode = "EXTEND_VIDEO"
    else:
        mode = video_generation_mode(
            start=bool(start_frame_media_id), end=bool(end_frame_media_id), references=bool(reference_media_ids)
        )

    model_key, is_omni = resolve_video_model_key(
        model,
        mode=mode,
        is_portrait=is_portrait,
        duration_seconds=duration_seconds,
        resolution=resolution,
        service_tier=service_tier,
        extra_valid_keys=valid_video_model_keys,
    )

    ql = build_structured_prompt(prompt) if prompt else None
    text_input = jspb_msg({3: ql}) if ql else None
    ctx = build_client_context(project_id, recaptcha_token=recaptcha_token)

    scene_dest = jspb_msg({1: scene_id, 2: scene_position or 0}) if scene_id is not None else None
    batch_meta = jspb_msg({1: str(uuid.uuid4()), 3: scene_dest})

    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ValidationError(f"count must be a positive integer, got {count!r}.")
    media_uuids = [str(uuid.uuid4()) for _ in range(count)]
    rpc_id = RPC_VIDEO_TEXT  # reassigned per item below; the loop always runs (count >= 1)
    items: list[Any] = []

    for i, m_uuid in enumerate(media_uuids):
        wf_seed = str(uuid.uuid4()) if (workflow_id or scene_id) else None
        dest = _build_dest_metadata(
            m_uuid,
            scene_id=scene_id,
            workflow_id=workflow_id,
            workflow_seed_uuid=wf_seed,
        )
        item_seed = (seed + i) if seed is not None else random.randint(1, 2_147_483_646)

        if is_omni:
            omni_prompt = jspb_msg({1: prompt.strip(), 3: ql}) if prompt.strip() else None
            first_f = _build_frame_input(start_frame_media_id) if start_frame_media_id else None
            last_f = _build_frame_input(end_frame_media_id) if end_frame_media_id else None
            refs = [_build_frame_input(rid) for rid in (reference_media_ids or [])]
            src_vid = (
                jspb_msg({2: extend_video_media_id, 3: extend_start_frame, 4: extend_end_frame})
                if extend_video_media_id
                else None
            )
            items.append(
                jspb_msg(
                    {
                        2: model_key,
                        3: omni_prompt,
                        4: first_f,
                        5: last_f,
                        6: src_vid,
                        7: refs,
                        11: dest,
                        12: aspect_code,
                    }
                )
            )
            rpc_id = RPC_VIDEO_EXPERIMENTAL
        elif mode == "UPSAMPLE_VIDEO":
            items.append(
                jspb_msg(
                    {
                        1: jspb_msg({2: upsample_video_media_id}),
                        3: aspect_code,
                        4: item_seed,
                        5: dest,
                        7: res_code,
                        32: model_key,
                    }
                )
            )
            rpc_id = RPC_VIDEO_UPSAMPLE
        elif mode == "EDIT_VIDEO":
            refs = [_build_frame_input(rid) for rid in (reference_media_ids or [])]
            src_vid = jspb_msg(
                {
                    2: edit_video_media_id,
                    3: edit_start_frame,
                    4: edit_end_frame,
                    6: (
                        duration_to_pb(edit_start_time_seconds)
                        if edit_start_time_seconds is not None
                        else None
                    ),
                    7: (
                        duration_to_pb(edit_end_time_seconds)
                        if edit_end_time_seconds is not None
                        else None
                    ),
                }
            )
            items.append(
                jspb_msg(
                    {
                        1: src_vid,
                        2: text_input,
                        3: model_key,
                        4: aspect_code,
                        5: dest,
                        9: refs,
                        13: res_msg,
                    }
                )
            )
            rpc_id = RPC_VIDEO_EDIT
        elif mode == "EXTEND_VIDEO":
            refs = [_build_frame_input(rid) for rid in (reference_media_ids or [])]
            src_vid = jspb_msg(
                {
                    2: extend_video_media_id,
                    3: extend_start_frame,
                    4: extend_end_frame,
                }
            )
            items.append(
                jspb_msg(
                    {
                        1: src_vid,
                        2: text_input,
                        3: model_key,
                        4: aspect_code,
                        6: dest,
                        9: refs,
                        13: res_msg,
                    }
                )
            )
            rpc_id = RPC_VIDEO_EXTEND
        elif mode == "START_END_FRAMES":
            items.append(
                jspb_msg(
                    {
                        1: text_input,
                        2: model_key,
                        3: aspect_code,
                        5: _build_frame_input(start_frame_media_id or ""),
                        6: _build_frame_input(end_frame_media_id or ""),
                        7: dest,
                    }
                )
            )
            rpc_id = RPC_VIDEO_START_END_FRAMES
        elif mode == "START_FRAME":
            items.append(
                jspb_msg(
                    {
                        1: text_input,
                        2: model_key,
                        3: aspect_code,
                        5: _build_frame_input(start_frame_media_id or ""),
                        6: dest,
                        10: res_msg,
                    }
                )
            )
            rpc_id = RPC_VIDEO_START_FRAME
        elif mode == "REFERENCES":
            refs = [_build_frame_input(rid) for rid in (reference_media_ids or [])]
            items.append(
                jspb_msg(
                    {
                        1: text_input,
                        2: refs,
                        3: model_key,
                        4: aspect_code,
                        6: dest,
                        12: res_msg,
                    }
                )
            )
            rpc_id = RPC_VIDEO_REFERENCES
        else:
            items.append(
                jspb_msg(
                    {
                        1: text_input,
                        2: model_key,
                        3: aspect_code,
                        5: dest,
                        8: res_msg,
                    }
                )
            )
            rpc_id = RPC_VIDEO_TEXT

    return rpc_id, jspb_msg({1: items, 2: ctx, 3: batch_meta}), media_uuids


def build_poll_status_req(media_ids: list[str]) -> list[Any]:
    return jspb_msg({3: [jspb_msg({1: mid}) for mid in media_ids]})


def build_save_video_frame_req(
    project_id: str,
    video_media_id: str,
    timestamp_seconds: float,
    *,
    file_name: str = "captured_frame.png",
) -> list[Any]:
    return jspb_msg(
        {
            1: video_media_id,
            2: duration_to_pb(max(0.0, timestamp_seconds)),
            4: str(uuid.uuid4()),
            5: str(uuid.uuid4()),
            7: [1],
            8: file_name,
        }
    )
