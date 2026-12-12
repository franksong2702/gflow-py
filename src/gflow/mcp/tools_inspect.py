"""Offline quality checks for retained, profile-owned scene exports."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import stat
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, BinaryIO

from ..exceptions import ERR_INTERNAL, GFlowError, NotFoundError, RateLimitedError, ValidationError
from ..media_inspect import inspect_media
from ..media_probe import detect_video_mime
from ..paths import get_home_dir
from ._errors import structured_tool
from ._fileroutes import EXPORT_RETENTION_SECONDS
from ._jobs import JOB_RETENTION_SECONDS
from ._toolctx import ToolContext

_MAX_EXPORT_BYTES = 512 * 1024 * 1024
_JOB_ID = re.compile(r"job_[0-9a-f]{16}")
_EXPORT_NAME = re.compile(r"gflow_scene_[A-Za-z0-9_-]{1,8}_[0-9]{1,12}_[a-f0-9]{6}\.mp4")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_RESULT_FIELDS = ("mime_type", "file_size_bytes", "decoded", "width", "height", "duration_seconds",
                  "has_audio", "decoded_visual_frames", "flags")


def _retained_job(record: dict[str, Any], job_id: str, profile: str) -> None:
    if (
        record.get("job_id") != job_id
        or record.get("op") != "scene_export"
        or record.get("kind") != "scene_export"
        or record.get("status") != "completed"
        or record.get("profile") != profile
    ):
        raise NotFoundError("No retained completed scene export was found for this profile.")
    created = record.get("created_at_epoch")
    if type(created) is not int or not 0 <= time.time() - created <= JOB_RETENTION_SECONDS:
        raise NotFoundError("No retained completed scene export was found for this profile.")


def _matches_job_filename(filename: str, scene_id: Any, job_id: str) -> bool:
    if filename == f"gflow_scene_{job_id}.mp4":
        return True
    return (
        _EXPORT_NAME.fullmatch(filename) is not None
        and isinstance(scene_id, str)
        and filename.startswith(f"gflow_scene_{scene_id[:8]}_")
        and filename.endswith(f"_{job_id[-6:]}.mp4")
    )


def _verified_filename(root: Path, record: dict[str, Any], job_id: str) -> str:
    filename = record.get("export_filename")
    if not isinstance(filename, str) or not _matches_job_filename(filename, record.get("scene_id"), job_id):
        raise ValidationError("The retained job has an invalid managed export name.")
    saved_path = record.get("saved_path")
    if not isinstance(saved_path, str) or Path(saved_path).absolute() != root / filename:
        raise ValidationError("The retained job does not point to its managed export.")
    return filename


def _open_export(root: Path, name: str) -> BinaryIO:
    # The server's GFLOW_HOME is operator configuration. Pin its exports subdirectory
    # and open the single validated child through that descriptor without following links.
    if os.open not in os.supports_dir_fd or not all(
        hasattr(os, flag) for flag in ("O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK")
    ):
        raise ValidationError("Safe managed export inspection is unavailable on this platform.")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    directory_fd = os.open(root, flags | os.O_DIRECTORY)
    try:
        return os.fdopen(os.open(name, flags, dir_fd=directory_fd), "rb")
    finally:
        os.close(directory_fd)


def _verify_source(info: os.stat_result, size: int) -> None:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValidationError("The managed export must be a regular file without filesystem links.")
    if time.time() - info.st_mtime > EXPORT_RETENTION_SECONDS:
        raise NotFoundError("The managed scene export has expired.")
    if info.st_size != size:
        raise ValidationError("The managed export size does not match the retained job.")


def _snapshot_export(source: BinaryIO, snapshot: Path, size: int, sha256: str) -> None:
    _verify_source(os.fstat(source.fileno()), size)
    remaining = size
    digest = hashlib.sha256()
    with snapshot.open("xb") as out:
        while chunk := source.read(min(256 * 1024, remaining + 1)):
            remaining -= len(chunk)
            if remaining < 0:
                raise ValidationError("The managed export size does not match the retained job.")
            digest.update(chunk)
            out.write(chunk)
    if remaining or digest.hexdigest() != sha256:
        raise ValidationError("The managed export checksum does not match the retained job.")
    with snapshot.open("rb") as verified:
        if detect_video_mime(verified.read(64)) != ("video/mp4", ".mp4"):
            raise ValidationError("The verified export is not an MP4 video.")


def _inspect_export(root: Path, record: dict[str, Any], job_id: str) -> dict[str, Any]:
    name = _verified_filename(root, record, job_id)
    size = record.get("file_size_bytes")
    sha256 = record.get("sha256")
    if type(size) is not int or not 0 < size <= _MAX_EXPORT_BYTES:
        raise ValidationError("The managed export size is invalid or exceeds 512 MiB.")
    if not isinstance(sha256, str) or _SHA256.fullmatch(sha256) is None:
        raise ValidationError("The retained job has no valid export checksum.")
    try:
        with TemporaryDirectory(prefix="gflow-inspect-") as directory:
            snapshot = Path(directory) / "export.mp4"
            with _open_export(root, name) as source:
                _snapshot_export(source, snapshot, size, sha256)
            report = inspect_media(snapshot)
    except FileNotFoundError as exc:
        raise NotFoundError("The managed scene export is missing.") from exc
    except OSError as exc:
        raise ValidationError("The managed scene export cannot be opened safely.") from exc
    return {
        "ok": True,
        "job_id": job_id,
        **{field: report[field] for field in _RESULT_FIELDS},
        "frames": [{"index": frame["index"], "near_black": frame["near_black"]} for frame in report["frames"]],
    }


def register(ctx: ToolContext) -> None:
    """Register a read-only scene export inspector with one active worker per server."""
    root = get_home_dir(create=False).absolute() / "exports"
    active: asyncio.Task[dict[str, Any]] | None = None

    @ctx.mcp.tool()
    @structured_tool
    async def flow_inspect_export(job_id: str) -> dict[str, Any]:
        """Check local decode, dimensions, duration, audio and frame flags for a completed Scene MP4 export.

        Use the job_id returned by flow_scene_export_mp4. This tool uses the server's managed
        copy and the active profile. The result contains sample metadata. It spends no credits.
        """
        nonlocal active
        if _JOB_ID.fullmatch(job_id) is None:
            raise ValidationError("Pass the job_id from a completed Scene MP4 export.")
        record = ctx.jobs.lookup(job_id=job_id)
        _retained_job(record, job_id, ctx.resolved_profile)
        if active is not None and not active.done():
            raise RateLimitedError("A scene export inspection is already running. Retry inspection after it finishes.")

        task = asyncio.create_task(asyncio.to_thread(_inspect_export, root, record, job_id))
        active = task
        # A cancelled client cannot stop a thread. Keep the slot until it exits and
        # retrieve its result or exception even if the caller has already disconnected.
        task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        try:
            return await asyncio.shield(task)
        except GFlowError:
            raise
        except Exception as exc:
            raise GFlowError(
                "Local scene export inspection failed.", error_code=ERR_INTERNAL,
                retriable=False, charged="no", next_action="none",
            ) from exc
