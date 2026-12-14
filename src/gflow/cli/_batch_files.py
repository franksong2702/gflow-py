"""Adapt CLI files and references to one shared generation advance."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .. import _model_policy as defaults
from .._batch import Row
from .._batch_budget import configure
from .._batch_engine import advance_row
from ..exceptions import ValidationError
from ..preflight import _video_duration
from ._batch_driver import SDKDriver
from ._render_checkpoint import RenderCheckpoint, _digest, reconcile


def file_budget(doc: Row, cap: int | None, persistent: bool) -> None:
    if cap is None and "budget" not in doc:
        return
    if not persistent:
        raise ValidationError("A batch budget requires a persistent checkpoint.")
    new = not doc.get("scopes") and not doc.get("projects") and "budget" not in doc
    configure(doc, cap, new=new)
    doc.setdefault("revision", 1)
    doc["budget_checksum"] = _digest(doc["budget"])


def _arguments(step: Row, op: str, project: str | None, resolve: Callable[[Any], Any]) -> Row:
    if op == "frame_save":
        video = resolve(step.get("video_media_id"))
        if not video:
            raise ValidationError("Missing video_media_id for frame_save.")
        return dict(project_id=project, video_media_id=video, timestamp_seconds=float(step.get("at", step.get("timestamp", 0))))
    aspect = step.get("aspect") or step.get("aspect_ratio")
    refs = step.get("refs", step.get("references"))
    args: Row = dict(project_id=project, prompt=str(step.get("prompt") or ""),
                references=resolve(refs) if refs else None, wait=False)
    if op == "generate_image":
        return dict(args, model=str(step.get("model") or defaults.IMAGE), aspect_ratio=aspect or "16:9",
                    base_image=resolve(step.get("base_image")), seed=step.get("seed"))
    args["resolution"] = str(step.get("resolution") or "720p")
    if op in {"edit_video", "extend_video"}:
        # Only edit accepts the legacy video alias. Extend must use video_media_id.
        video = step.get("video") if op == "edit_video" else None
        args["video_media_id"] = resolve(video or step.get("video_media_id"))
        if not args["video_media_id"]:
            raise ValidationError("Missing source video.")
    if op == "edit_video":
        return dict(args, model=str(step.get("model") or defaults.VIDEO_EDIT), aspect_ratio=aspect,
                    start_time_seconds=step.get("start_time_seconds"), end_time_seconds=step.get("end_time_seconds"),
                    seed=step.get("seed"))
    args.update(model=str(step.get("model") or defaults.VIDEO), aspect_ratio=aspect or "16:9",
                duration_seconds=_video_duration(step))
    if op == "generate_video":
        args.update(start_frame=resolve(step.get("start_frame")), end_frame=resolve(step.get("end_frame")),
                    scene_id=resolve(step.get("scene_id")), seed=step.get("seed"))
    return args


async def advance_file(driver: SDKDriver, doc: Row, steps: list[Row], index: int, key: str,
                       project: str | None, checkpoint: RenderCheckpoint, resolve: Callable[[Any], Any]) -> None:
    step = steps[index]
    op: str = step["op"].strip().lower().replace("-", "_")
    if op in {"edit", "extend"}:
        op += "_video"
    saved = checkpoint.record
    row = dict(saved, op=op, count=checkpoint.count, step_id=key,
               status="running" if saved["state"] == "running" else "pending")
    args = _arguments(step, op, project, resolve) if row["status"] == "pending" else {}

    def save() -> None:
        # Older CLI versions must also stop after an interrupted dispatch.
        status = row["status"]
        saved.update(state="uncertain" if status == "submitting" else status)
        for field in ("media_ids", "completed_media_ids", "failed_media_ids", "frame_checks", "idempotency_key"):
            if field in row:
                saved[field] = row[field]
        if saved.get("media_ids"):
            saved["media_id"] = saved["media_ids"][0]
        if "budget" in doc:
            doc["budget_checksum"] = _digest(doc["budget"])
        checkpoint.save(saved)

    record = doc if "budget" in doc else {"revision": 1}
    identity = _digest([key, project, saved.get("attempt_id")])
    waiting = bool(step.get("wait", True))
    recovering = row["status"] == "running"
    driver.wait = recovering and waiting
    await advance_row(driver, save, record, row, project or "", steps, index, args, identity)
    if not recovering and row["status"] == "running" and waiting and op != "frame_save":
        driver.wait = True
        await advance_row(driver, save, record, row, project or "", steps, index, {}, identity)
    if row["status"] not in {"completed", "running"}:
        raise reconcile(row.get("media_ids"))
