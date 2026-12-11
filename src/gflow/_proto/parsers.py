"""Response parsers for accounts, models, projects, media, workflows and scenes."""

from __future__ import annotations

import math
from datetime import date
from typing import Any

from ..types import (
    AccountCredits,
    MediaItem,
    ModelVariant,
    Project,
    ProjectContents,
    Scene,
    SceneClip,
    UserAccount,
    WorkflowItem,
)
from .common import _safe_get, pb_to_seconds

# ── Response Parsers ─────────────────────────────────────────────────────────


def parse_user_account(raw: Any) -> UserAccount:
    text = str(raw)
    import re

    emails = re.findall(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+", text)
    uid = None
    try:
        uid = raw[0][0][2][0]
    except (IndexError, KeyError, TypeError):
        pass
    name = None
    photo = None
    urls = re.findall(r"https://lh3\.googleusercontent\.com/[^\s\"'\\]+", text)
    if urls:
        photo = urls[0]
    return UserAccount(
        user_id=str(uid) if uid else None,
        email=emails[0] if emails else None,
        display_name=name,
        photo_url=photo,
    )


def _as_int(val: Any, default: int = 0) -> int:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return int(val)
    if isinstance(val, str) and val.strip().lstrip("-").isdigit():
        return int(val.strip())
    return default


def parse_credits(raw: Any) -> AccountCredits:
    if not isinstance(raw, list):
        return AccountCredits(total_credits=0, subscription_credits=0)
    total = _as_int(_safe_get(raw, 0, 0), 0)
    service_tier = _safe_get(raw, 1)
    paygate_tier = _safe_get(raw, 2)
    topup = _as_int(_safe_get(raw, 4, 0), 0)
    sub_credits = _as_int(_safe_get(raw, 5, total), total)
    renew_pb = _safe_get(raw, 6)
    renew_epoch = _as_int(renew_pb[0], 0) if isinstance(renew_pb, list) and renew_pb else None
    return AccountCredits(
        total_credits=total,
        subscription_credits=sub_credits,
        topup_credits=topup,
        service_tier=int(service_tier) if isinstance(service_tier, int) else None,
        paygate_tier=int(paygate_tier) if isinstance(paygate_tier, int) else None,
        renews_at_epoch=renew_epoch,
    )


def _parse_htrjv_date(slot: Any) -> str | None:
    if not isinstance(slot, list) or len(slot) != 3:
        return None
    if not all(type(part) is int for part in slot):
        return None
    try:
        return date(slot[0], slot[1], slot[2]).isoformat()
    except ValueError:
        return None


def _parse_htrjv_tier_costs(raw_slots: Any) -> dict[int, int]:
    """Parse `u[4]` tier credit pricing: `[[tier_int, [[None, credits_int]]], ...]`."""
    out: dict[int, int] = {}
    if not isinstance(raw_slots, list):
        return out
    for slot in raw_slots:
        if not isinstance(slot, list) or len(slot) != 2 or type(slot[0]) is not int:
            continue
        tier = slot[0]
        body = slot[1]
        if not isinstance(body, list) or not body:
            continue
        first = body[0]
        if isinstance(first, list) and len(first) >= 2 and type(first[1]) is int:
            out[tier] = first[1]
    return out


def parse_models(raw: Any) -> list[ModelVariant]:
    root = _safe_get(raw, 0)
    if not isinstance(root, list):
        return []
    out: list[ModelVariant] = []
    for idx, kind in ((4, "video"), (5, "image"), (7, "audio")):
        families = _safe_get(root, idx, [])
        if not isinstance(families, list):
            continue
        for fam in families:
            if not isinstance(fam, list) or len(fam) < 2:
                continue
            fam_title = str(_safe_get(fam, 0, kind))
            fam_id = str(_safe_get(fam, 3, fam_title.lower().replace(" ", "_")))
            raw_enabled = _safe_get(fam, 2)
            fam_enabled = raw_enabled if isinstance(raw_enabled, bool) else None
            fam_retirement = _parse_htrjv_date(_safe_get(fam, 6))
            usages = _safe_get(fam, 1, [])
            if not isinstance(usages, list):
                continue
            for u in usages:
                if not isinstance(u, list) or not u:
                    continue
                key = str(u[0])
                dur = _safe_get(u, 16)
                caps: list[int] = []
                cap_tree = _safe_get(u, 7)
                if isinstance(cap_tree, list):
                    _collect_ints(cap_tree, caps)
                tier_costs = _parse_htrjv_tier_costs(_safe_get(u, 4))
                out.append(
                    ModelVariant(
                        key=key,
                        family_id=fam_id,
                        family_title=fam_title,
                        kind=kind,
                        duration_seconds=int(dur) if isinstance(dur, int) else None,
                        capabilities=sorted(set(caps)),
                        enabled=fam_enabled,
                        retirement_date=fam_retirement,
                        credits_by_tier=tier_costs,
                    )
                )
    return out


def _collect_ints(node: Any, acc: list[int]) -> None:
    if isinstance(node, int):
        acc.append(node)
    elif isinstance(node, list):
        for child in node:
            _collect_ints(child, acc)


def parse_project(entry: Any) -> Project | None:
    if not isinstance(entry, list) or len(entry) < 2:
        return None
    pid = _safe_get(entry, 0)
    if not isinstance(pid, str) or not pid:
        return None
    pid = pid.removeprefix("projects/").removeprefix("tools/PINHOLE/projects/")
    meta = _safe_get(entry, 1, [])
    title = "Untitled"
    created_epoch = None
    thumb = None
    cover_id = None
    if isinstance(meta, list):
        if isinstance(_safe_get(meta, 0), str):
            title = meta[0]
        ts = _safe_get(meta, 2)
        if isinstance(ts, list) and ts and isinstance(ts[0], int):
            created_epoch = ts[0]
        if isinstance(_safe_get(meta, 3), str):
            thumb = meta[3]
        if isinstance(_safe_get(meta, 4), str):
            cover_id = meta[4]
        elif isinstance(_safe_get(meta, 1), str) and len(meta) == 2:
            cover_id = meta[1]
    return Project(
        id=pid,
        title=title,
        created_at_epoch=created_epoch,
        thumbnail_url=thumb,
        cover_media_id=cover_id,
    )


def parse_project_list(raw: Any) -> list[Project]:
    items = _safe_get(raw, 0, [])
    if not isinstance(items, list):
        return []
    out: list[Project] = []
    for item in items:
        proj = parse_project(item)
        if proj:
            out.append(proj)
    return out


def parse_media_item(entry: Any) -> MediaItem | None:
    if not isinstance(entry, list) or not entry:
        return None
    mid = _safe_get(entry, 0)
    if not isinstance(mid, str) or not mid:
        return None
    project_id = _safe_get(entry, 1)
    workflow_id = _safe_get(entry, 2)

    meta = _safe_get(entry, 5, [])
    created_epoch = None
    prompt = None
    thumb_url = None
    model_key = None
    status = "completed"
    err_msg = None

    spec_aspect_code: int | None = None
    spec_res_code: int | None = None

    if isinstance(meta, list):
        ts = _safe_get(meta, 0)
        if isinstance(ts, list) and ts and isinstance(ts[0], int):
            created_epoch = ts[0]
        if isinstance(_safe_get(meta, 1), str):
            prompt = meta[1]
        if isinstance(_safe_get(meta, 5), str) and meta[5].startswith("http"):
            thumb_url = meta[5]
        if isinstance(_safe_get(meta, 10), str) and meta[10].startswith("http"):
            thumb_url = meta[10]
        gen_info = _safe_get(meta, 6)
        if isinstance(gen_info, list):
            spec = _safe_get(gen_info, 1)
            if isinstance(spec, list) and spec and isinstance(spec[0], list) and spec[0]:
                if isinstance(spec[0][0], str):
                    model_key = spec[0][0]
                raw_asp = _safe_get(spec[0], 4)
                if isinstance(raw_asp, int) and not isinstance(raw_asp, bool):
                    spec_aspect_code = raw_asp
                raw_res = _safe_get(spec[0], 5)
                if isinstance(raw_res, int) and not isinstance(raw_res, bool):
                    spec_res_code = raw_res
                elif isinstance(raw_res, list) and raw_res and isinstance(raw_res[0], int):
                    spec_res_code = raw_res[0]
            if not prompt:
                p_list = _safe_get(gen_info, 2)
                if isinstance(p_list, list) and p_list and isinstance(p_list[0], list) and p_list[0]:
                    if isinstance(p_list[0][0], str):
                        prompt = p_list[0][0]
        # Status info at meta[8] (`field 9`) when pending / running / failed
        state_box = _safe_get(meta, 8)
        if isinstance(state_box, list) and state_box:
            code = _safe_get(state_box, 0)
            if code in (1, 2, 6):
                status = "running"
            elif code in (4, 5, 7):
                status = "failed"
                if isinstance(_safe_get(state_box, 1), str):
                    err_msg = state_box[1]

    img_box = _safe_get(entry, 6)
    vid_box = _safe_get(entry, 7)

    image_url = None
    video_url = None
    mime_type = None
    width = None
    height = None
    duration_sec = None
    media_type = "pending" if status == "running" else ("failed" if status == "failed" else "unknown")

    if isinstance(img_box, list):
        media_type = "image"
        sub = _safe_get(img_box, 1)
        if isinstance(sub, list):
            if isinstance(_safe_get(sub, 3), str):
                image_url = sub[3]
            if isinstance(_safe_get(sub, 6), str):
                mime_type = sub[6]
        dims = _safe_get(img_box, 2)
        if isinstance(dims, list) and len(dims) >= 2:
            if isinstance(dims[0], int):
                width = dims[0]
            if isinstance(dims[1], int):
                height = dims[1]
        alt = _safe_get(img_box, 5)
        if not image_url and isinstance(alt, list) and isinstance(_safe_get(alt, 1), str):
            image_url = alt[1]
        if not image_url and thumb_url and "flow-content.google/image/" in thumb_url:
            image_url = thumb_url

    # Provenance of width/height: real values present in the response are "reported"; values derived
    # below from the aspect-ratio / resolution enum codes are flagged "inferred_from_aspect".
    dims_source: str | None = None
    if isinstance(vid_box, list) and vid_box:
        media_type = "video"
        vid_aspect_code = spec_aspect_code
        v0 = _safe_get(vid_box, 0)
        if isinstance(v0, list):
            if not prompt and isinstance(_safe_get(v0, 7), str):
                prompt = v0[7]
            if isinstance(_safe_get(v0, 8), str) and v0[8].startswith("http"):
                video_url = v0[8]
                mime_type = "video/mp4"
            if not model_key and isinstance(_safe_get(v0, 12), str):
                model_key = v0[12]
            raw_v_asp = _safe_get(v0, 16)
            if isinstance(raw_v_asp, int) and not isinstance(raw_v_asp, bool):
                vid_aspect_code = raw_v_asp
        v_meta = _safe_get(vid_box, 1)
        if isinstance(v_meta, list):
            w_raw = _safe_get(v_meta, 0)
            h_raw = _safe_get(v_meta, 1)
            if (
                isinstance(w_raw, int)
                and not isinstance(w_raw, bool)
                and isinstance(h_raw, int)
                and not isinstance(h_raw, bool)
                and w_raw > 0
                and h_raw > 0
            ):
                width, height = w_raw, h_raw
                dims_source = "reported"
            dur_pb = _safe_get(v_meta, 2)
            if isinstance(dur_pb, list) and dur_pb and isinstance(dur_pb[0], (int, float)):
                nanos = float(dur_pb[1]) / 1e9 if len(dur_pb) > 1 and isinstance(dur_pb[1], (int, float)) else 0.0
                duration_sec = round(float(dur_pb[0]) + nanos, 2)
        if not video_url:
            uploaded_box = _safe_get(vid_box, 4)
            if isinstance(uploaded_box, list):
                up_url = _safe_get(uploaded_box, 2)
                if isinstance(up_url, str) and up_url.startswith("http"):
                    video_url = up_url
                    mime_type = mime_type or "video/mp4"
        if not video_url or not thumb_url:
            playback_box = _safe_get(vid_box, 5)
            if isinstance(playback_box, list):
                pb_urls = _safe_get(playback_box, 1)
                if isinstance(pb_urls, list):
                    if not video_url and isinstance(_safe_get(pb_urls, 0), str) and pb_urls[0].startswith("http"):
                        video_url = pb_urls[0]
                        mime_type = mime_type or "video/mp4"
                    if not thumb_url and isinstance(_safe_get(pb_urls, 1), str) and pb_urls[1].startswith("http"):
                        thumb_url = pb_urls[1]
        if width is None and height is None and vid_aspect_code in (0, 1, 2):
            dims_source = "inferred_from_aspect"
            eff_res = spec_res_code
            if eff_res not in (1, 2, 3, 4):
                low_mk = (model_key or "").lower()
                if "4k" in low_mk:
                    eff_res = 3
                elif "1080p" in low_mk:
                    eff_res = 2
                else:
                    eff_res = 1
            long_short_map = {1: (1280, 720), 2: (1920, 1080), 3: (3840, 2160), 4: (640, 360)}
            long_side, short_side = long_short_map[eff_res]
            if vid_aspect_code == 1:  # 9:16 portrait
                width, height = short_side, long_side
            elif vid_aspect_code == 2:  # 16:9 landscape
                width, height = long_side, short_side
            else:  # 1:1 square
                width, height = short_side, short_side
    if dims_source is None and width is not None and height is not None:
        dims_source = "reported"

    if status == "completed" and not (image_url or video_url):
        # Still rendering if neither image_url nor video_url has materialized yet
        if status != "failed":
            status = "running"
            if media_type == "unknown":
                media_type = "pending"

    return MediaItem(
        id=mid,
        project_id=project_id if isinstance(project_id, str) else None,
        workflow_id=workflow_id if isinstance(workflow_id, str) else None,
        media_type=media_type,
        status=status,
        prompt=prompt,
        model_key=model_key,
        mime_type=mime_type,
        width=width,
        height=height,
        dimensions_source=dims_source,
        duration_seconds=duration_sec,
        image_url=image_url,
        video_url=video_url,
        thumbnail_url=thumb_url,
        created_at_epoch=created_epoch,
        error_message=err_msg,
    )


def _parse_duration_str(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
        return round(float(val), 2)
    if isinstance(val, str):
        cleaned = val.strip()
        if cleaned.endswith("s"):
            cleaned = cleaned[:-1].strip()
        try:
            parsed = float(cleaned)
            if math.isfinite(parsed) and parsed > 0:
                return round(parsed, 2)
        except ValueError:
            pass
    return None


def parse_video_upload_response(
    raw: Any,
    *,
    project_id: str | None = None,
    mime_type: str = "video/mp4",
) -> MediaItem | None:
    """Parse JSON response returned by Google Flow's Scotty ``/upload/v1/flow/upload/video/{project_id}``."""
    if not isinstance(raw, dict):
        return None
    media_obj = raw.get("media") if isinstance(raw.get("media"), dict) else {}
    wf_obj = raw.get("workflow") if isinstance(raw.get("workflow"), dict) else {}

    mid = raw.get("mediaId") or raw.get("media_id") or media_obj.get("name")
    if not isinstance(mid, str) or not mid.strip():
        return None
    mid = mid.strip()

    pid = (
        media_obj.get("projectId")
        or media_obj.get("project_id")
        or wf_obj.get("projectId")
        or wf_obj.get("project_id")
        or project_id
    )
    wf_id = wf_obj.get("name") or media_obj.get("workflowId") or media_obj.get("workflow_id")

    vid_obj = media_obj.get("video") if isinstance(media_obj.get("video"), dict) else {}
    dims_obj = vid_obj.get("dimensions") if isinstance(vid_obj.get("dimensions"), dict) else {}
    w_raw = dims_obj.get("width")
    h_raw = dims_obj.get("height")
    width = int(w_raw) if isinstance(w_raw, int) and not isinstance(w_raw, bool) and w_raw > 0 else None
    height = int(h_raw) if isinstance(h_raw, int) and not isinstance(h_raw, bool) and h_raw > 0 else None
    duration_sec = _parse_duration_str(dims_obj.get("length"))

    meta_obj = media_obj.get("mediaMetadata") if isinstance(media_obj.get("mediaMetadata"), dict) else {}
    status_obj = meta_obj.get("mediaStatus") if isinstance(meta_obj.get("mediaStatus"), dict) else {}
    raw_status = str(status_obj.get("mediaGenerationStatus") or "").upper()
    if "FAILED" in raw_status or "ERROR" in raw_status:
        status = "failed"
    elif "COMPLETE" in raw_status or "SUCCESS" in raw_status:
        status = "completed"
    else:
        status = "running"

    return MediaItem(
        id=mid,
        project_id=str(pid) if isinstance(pid, str) and pid else project_id,
        workflow_id=str(wf_id) if isinstance(wf_id, str) and wf_id else None,
        media_type="video",
        status=status,
        mime_type=mime_type,
        width=width,
        height=height,
        dimensions_source="reported" if (width is not None and height is not None) else None,
        duration_seconds=duration_sec,
    )


def parse_generation_response(raw: Any) -> list[MediaItem]:
    """Parse media items from image (`ogiZ0b`/`Z9cAtf`), video (`*`), or poll (`jwpduf`) RPCs."""
    if not isinstance(raw, list):
        return []
    # Check candidate repeated MediaItem slots:
    # - Poll (`jwpduf`) / Image (`ogiZ0b`): field 1 -> raw[0]
    # - Video (`YhhmEf` etc.): field 4 -> raw[3] (or raw[0])
    # - Upload / Save frame (`maseQ`/`jeNy9c`): single MediaItem at raw[0]
    for candidate_idx in (3, 0, 1):
        slot = _safe_get(raw, candidate_idx)
        if isinstance(slot, list) and slot:
            # Is `slot` itself a single MediaItem `[uuid_str, project_id, ...]`?
            if isinstance(slot[0], str) and len(slot) >= 6:
                parsed = parse_media_item(slot)
                if parsed:
                    return [parsed]
            # Or a repeated list of MediaItems `[[uuid_str, ...], ...]`?
            if isinstance(slot[0], list):
                items = [parse_media_item(entry) for entry in slot]
                valid = [it for it in items if it is not None]
                if valid:
                    return valid
    return []


def parse_workflow(entry: Any) -> WorkflowItem | None:
    if not isinstance(entry, list) or len(entry) < 4:
        return None
    wid = _safe_get(entry, 0)
    if not isinstance(wid, str) or not wid:
        return None
    meta = _safe_get(entry, 3, [])
    pid = str(_safe_get(entry, 4, ""))
    title = "Untitled clip"
    primary_mid = None
    c_epoch = None
    u_epoch = None
    if isinstance(meta, list):
        if isinstance(_safe_get(meta, 0), str):
            title = meta[0]
        ts1 = _safe_get(meta, 1)
        if isinstance(ts1, list) and ts1 and isinstance(ts1[0], int):
            c_epoch = ts1[0]
        if isinstance(_safe_get(meta, 4), str):
            primary_mid = meta[4]
        ts2 = _safe_get(meta, 6)
        if isinstance(ts2, list) and ts2 and isinstance(ts2[0], int):
            u_epoch = ts2[0]
    return WorkflowItem(
        id=wid,
        project_id=pid,
        title=title,
        primary_media_id=primary_mid,
        created_at_epoch=c_epoch,
        updated_at_epoch=u_epoch,
    )


def parse_scene_clip(entry: Any) -> SceneClip | None:
    if not isinstance(entry, list) or len(entry) < 2:
        return None
    wf_box = _safe_get(entry, 0)
    scene_id = _safe_get(entry, 1)
    timing_box = _safe_get(entry, 2, [])
    if not isinstance(wf_box, list) or not isinstance(scene_id, str):
        return None
    workflow_id = _safe_get(wf_box, 0)
    if not isinstance(workflow_id, str):
        return None
    primary_media_id = None
    wf_meta = _safe_get(wf_box, 3)
    if isinstance(wf_meta, list) and isinstance(_safe_get(wf_meta, 4), str) and wf_meta[4]:
        primary_media_id = wf_meta[4]

    pos = 0
    dur = None
    start_t = None
    end_t = None
    if isinstance(timing_box, list):
        if isinstance(_safe_get(timing_box, 0), int):
            pos = timing_box[0]
        dur = pb_to_seconds(_safe_get(timing_box, 1))
        start_t = pb_to_seconds(_safe_get(timing_box, 2))
        end_t = pb_to_seconds(_safe_get(timing_box, 3))

    return SceneClip(
        clip_id=f"{scene_id}:{workflow_id}:{pos}",
        scene_id=scene_id,
        workflow_id=workflow_id,
        primary_media_id=primary_media_id,
        position=pos,
        duration_seconds=dur,
        start_time_seconds=start_t,
        end_time_seconds=end_t,
    )


def parse_scene(entry: Any, project_id: str, all_clips: list[SceneClip]) -> Scene | None:
    if not isinstance(entry, list) or not entry:
        return None
    sid = _safe_get(entry, 0)
    if not isinstance(sid, str) or not sid:
        return None
    title = str(_safe_get(entry, 1, "Untitled scene") or "Untitled scene")
    aspect_code = _safe_get(entry, 5)
    aspect = "9:16" if aspect_code == 1 else "16:9"
    scene_clips = sorted(
        [c for c in all_clips if c.scene_id == sid],
        key=lambda c: c.position,
    )
    return Scene(
        id=sid,
        project_id=project_id,
        title=title,
        aspect_ratio=aspect,
        clips=scene_clips,
    )


def parse_project_contents(project_id: str, raw: Any) -> ProjectContents:
    if not isinstance(raw, list):
        return ProjectContents(project_id=project_id)
    workflows = [
        w for w in (parse_workflow(e) for e in (_safe_get(raw, 1, []) or [])) if w is not None
    ]
    wf_primary = {w.id: w.primary_media_id for w in workflows if w.primary_media_id}
    media = [
        m for m in (parse_media_item(e) for e in (_safe_get(raw, 2, []) or [])) if m is not None
    ]
    media_by_id = {m.id: m for m in media}
    wf_latest_media: dict[str, MediaItem] = {}
    for m in media:
        if m.workflow_id:
            wf_latest_media[m.workflow_id] = m
    raw_clips = [
        c for c in (parse_scene_clip(e) for e in (_safe_get(raw, 6, []) or [])) if c is not None
    ]
    # Enrich clips with workflow's primary_media_id & duration when clip only carries workflow_id
    enriched_clips: list[SceneClip] = []
    for c in raw_clips:
        pmid = (
            c.primary_media_id
            or wf_primary.get(c.workflow_id)
            or (wf_latest_media[c.workflow_id].id if c.workflow_id in wf_latest_media else None)
        )
        m_obj = media_by_id.get(pmid) if pmid else wf_latest_media.get(c.workflow_id)
        enriched_clips.append(
            SceneClip(
                clip_id=c.clip_id,
                scene_id=c.scene_id,
                workflow_id=c.workflow_id,
                primary_media_id=pmid,
                position=c.position,
                duration_seconds=c.duration_seconds or (m_obj.duration_seconds if m_obj else None),
                start_time_seconds=c.start_time_seconds,
                end_time_seconds=c.end_time_seconds,
            )
        )
    scenes = [
        s
        for s in (
            parse_scene(e, project_id, enriched_clips) for e in (_safe_get(raw, 4, []) or [])
        )
        if s is not None
    ]
    return ProjectContents(
        project_id=project_id,
        workflows=workflows,
        media=media,
        scenes=scenes,
    )


def parse_create_or_get_scene(project_id: str, raw: Any) -> Scene | None:
    """Parse `rqZuUc` (`RPC_CREATE_SCENE`) / `O2COMe` (`[scene_entry, clip_entries]`) response."""
    if not isinstance(raw, list) or not raw:
        return None
    scene_entry = _safe_get(raw, 0)
    clip_entries = _safe_get(raw, 1, []) or []
    clips = [c for c in (parse_scene_clip(e) for e in clip_entries) if c is not None]
    if isinstance(scene_entry, list) and scene_entry and isinstance(scene_entry[0], str):
        return parse_scene(scene_entry, project_id, clips)
    return None


def parse_get_scene_response(
    project_id: str,
    scene_id: str,
    raw: Any,
    *,
    title: str = "Untitled scene",
    aspect_ratio: str = "16:9",
) -> Scene | None:
    """Parse `uwAyfb` (`RPC_GET_SCENE`) response (`[clip_entries, media_entries]`, `_.zB` in `js_5.js`)."""
    if not isinstance(raw, list):
        return None
    # If caller happened to receive `[scene_entry, clip_entries]` format, handle it too
    direct = parse_create_or_get_scene(project_id, raw)
    if direct is not None:
        return direct

    clip_entries = _safe_get(raw, 0, []) or []
    media_entries = _safe_get(raw, 1, []) or []
    if not isinstance(clip_entries, list):
        return None

    raw_clips = [c for c in (parse_scene_clip(e) for e in clip_entries) if c is not None]
    media_items = [
        m for m in (parse_media_item(e) for e in (media_entries if isinstance(media_entries, list) else []))
        if m is not None
    ]
    if not raw_clips and not media_items:
        return None

    media_by_id = {m.id: m for m in media_items}
    wf_latest_media: dict[str, MediaItem] = {}
    for m in media_items:
        if m.workflow_id:
            wf_latest_media[m.workflow_id] = m

    enriched_clips: list[SceneClip] = []
    for c in sorted(raw_clips, key=lambda item: item.position):
        pmid = c.primary_media_id or (
            wf_latest_media[c.workflow_id].id if c.workflow_id in wf_latest_media else None
        )
        m_obj = media_by_id.get(pmid) if pmid else wf_latest_media.get(c.workflow_id)
        enriched_clips.append(
            SceneClip(
                clip_id=c.clip_id,
                scene_id=c.scene_id or scene_id,
                workflow_id=c.workflow_id,
                primary_media_id=pmid,
                position=c.position,
                duration_seconds=c.duration_seconds or (m_obj.duration_seconds if m_obj else None),
                start_time_seconds=c.start_time_seconds,
                end_time_seconds=c.end_time_seconds,
            )
        )

    return Scene(
        id=scene_id,
        project_id=project_id,
        title=title,
        aspect_ratio=aspect_ratio,
        clips=enriched_clips,
    )
