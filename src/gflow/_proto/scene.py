"""Scene Builder request payload builders."""

from __future__ import annotations

from typing import Any

from ..exceptions import ValidationError
from ..types import (
    SceneClip,
)
from .common import duration_to_pb, jspb_msg
from .models import resolve_scene_aspect

# ── Scene Builder Payload Builders ───────────────────────────────────────────


def build_create_scene_req(
    project_id: str,
    title: str | None = None,
    *,
    aspect_ratio: str = "16:9",
    workflow_ids: list[str] | None = None,
    collection_id: str | None = None,
) -> list[Any]:
    return jspb_msg(
        {
            1: f"projects/{project_id}",
            2: workflow_ids or [],
            3: collection_id,
            4: title,
            5: resolve_scene_aspect(aspect_ratio),
        }
    )


def build_get_scene_req(project_id: str, scene_id: str) -> list[Any]:
    return jspb_msg({1: scene_id, 2: project_id})


def build_add_scene_clips_req(
    project_id: str,
    scene_id: str,
    workflow_ids: list[str],
    *,
    position: int | None = None,
    start_time_seconds: float | None = None,
    end_time_seconds: float | None = None,
) -> list[Any]:
    return jspb_msg(
        {
            1: project_id,
            2: scene_id,
            3: workflow_ids,
            4: position,
            5: duration_to_pb(start_time_seconds) if start_time_seconds is not None else None,
            6: duration_to_pb(end_time_seconds) if end_time_seconds is not None else None,
        }
    )


def build_scene_clip_pb(clip: SceneClip) -> list[Any]:
    workflow_ref = jspb_msg(
        {
            1: clip.workflow_id,
            4: jspb_msg({5: clip.primary_media_id}) if clip.primary_media_id else None,
        }
    )
    timing = jspb_msg(
        {
            1: clip.position,
            2: duration_to_pb(clip.duration_seconds) if clip.duration_seconds is not None else None,
            3: duration_to_pb(clip.start_time_seconds) if clip.start_time_seconds is not None else None,
            4: duration_to_pb(clip.end_time_seconds) if clip.end_time_seconds is not None else None,
        }
    )
    return jspb_msg(
        {
            1: workflow_ref,
            2: clip.scene_id,
            3: timing,
        }
    )


def build_set_scene_clips_req(
    project_id: str,
    scene_id: str,
    clips: list[SceneClip],
) -> list[Any]:
    reindexed = [
        SceneClip(
            clip_id=c.clip_id,
            scene_id=scene_id,
            workflow_id=c.workflow_id,
            primary_media_id=c.primary_media_id,
            position=idx,
            duration_seconds=c.duration_seconds,
            start_time_seconds=c.start_time_seconds,
            end_time_seconds=c.end_time_seconds,
        )
        for idx, c in enumerate(clips)
    ]
    return jspb_msg(
        {
            1: project_id,
            2: scene_id,
            3: [build_scene_clip_pb(c) for c in reindexed],
        }
    )


def build_rename_scene_req(project_id: str, scene_id: str, new_title: str) -> list[Any]:
    return jspb_msg(
        {
            1: project_id,
            2: scene_id,
            3: jspb_msg({1: scene_id, 2: new_title}),
            4: [["display_name"]],
        }
    )


def build_export_scene_start_req(clips: list[SceneClip]) -> list[Any]:
    """Build `GjQLTd` request to stitch & render Scene Builder clips into a single MP4.

    Per `erb`/`frb`/`grb` (`VOa` / `hrb` in `js_5.js`), each clip item sets:
    - field 1: `primary_media_id`
    - field 3: `start_time` (`google.protobuf.Duration`)
    - field 4: `end_time` (`google.protobuf.Duration`)
    """
    items: list[Any] = []
    for c in clips:
        if not c.primary_media_id:
            continue
        dur_default = (
            c.duration_seconds
            if (c.duration_seconds is not None and c.duration_seconds > 0)
            else 8.0
        )
        end_sec = (
            c.end_time_seconds
            if (c.end_time_seconds is not None and c.end_time_seconds > 0)
            else dur_default
        )
        start_sec = max(
            0.0,
            min(
                c.start_time_seconds if c.start_time_seconds is not None else 0.0,
                end_sec,
            ),
        )
        items.append(
            jspb_msg(
                {
                    1: c.primary_media_id,
                    3: duration_to_pb(start_sec),
                    4: duration_to_pb(end_sec),
                }
            )
        )
    if not items:
        raise ValidationError("Scene has no clips with primary_media_id to export.")
    return jspb_msg({1: items})
