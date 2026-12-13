"""Small CLI resume guard until CLI and MCP share a batch engine."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable, Awaitable
from uuid import uuid4

from .._batch_resolution import settled_outcome
from ..client import FlowClient
from ..exceptions import GFlowError
from ..types import MediaItem
from ._downloads import output_file_at

Row = dict[str, Any]


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _source(value: Any) -> Any:
    if isinstance(value, list):
        return [_source(v) for v in value]
    if isinstance(value, str) and value:
        path = Path(value).expanduser()
        if path.is_file():
            with path.open("rb") as stream:
                return [str(path.resolve()), hashlib.file_digest(stream, "sha256").hexdigest()]
    return value


def fingerprint(step: Row, resolve: Callable[[Any], Any]) -> str:
    inputs = {k: v for k, v in step.items() if k not in {
        "output", "download", "wait", "skip_existing", "step_id", "project_id"
    }}
    for key in ("refs", "references", "base_image", "start_frame", "end_frame",
                "video", "video_media_id", "scene_id"):
        if key in inputs:
            inputs[key] = _source(resolve(inputs[key]))
    return _digest(inputs)


def reconcile(ids: list[str] | None = None) -> GFlowError:
    return GFlowError("Batch result uncertain or checkpoint unverifiable. Check existing Flow media before resubmitting.",
                      retriable=False, next_action="reconcile", details={"media_ids": ids or []})


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _valid_signature(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _validate_step(row: Row) -> None:
    if "state" in row and not _valid_signature(row.get("fingerprint")):
        raise reconcile()
    for field in ("media_ids", "completed_media_ids", "failed_media_ids"):
        ids = row.get(field, [])
        if not isinstance(ids, list) or not all(_nonempty(mid) for mid in ids):
            raise reconcile()
    if not isinstance(row.get("files", {}), dict):
        raise reconcile()


def validate_checkpoint(doc: Any) -> Row:
    """Validate nested records before a project, upload or render can be created."""
    if not isinstance(doc, dict) or "scopes" not in doc:
        raise reconcile()
    for section in ("projects", "scopes"):
        buckets = doc.get(section, {})
        if not isinstance(buckets, dict):
            raise reconcile()
        for bucket in buckets.values():
            if not isinstance(bucket, dict):
                raise reconcile()
            for row in bucket.values():
                if not isinstance(row, dict):
                    raise reconcile()
                if section == "projects":
                    if not _valid_signature(row.get("signature")) or not _nonempty(row.get("id")):
                        raise reconcile()
                else:
                    _validate_step(row)
    return doc


def upload_signature(source: str | None, step: Row) -> str | None:
    if not source or "?" in source:
        return None
    return _digest([source, step.get("trim_start"), step.get("trim_end")])


def upload_matches(row: Row, source: str | None, step: Row) -> bool:
    signature = upload_signature(source, step)
    if not signature:
        return False
    if row.get("source_sig") == signature:
        return True
    # Old video entries did not record trim settings. Avoid silently reusing a different cut.
    if row.get("source_sig") == source and row.get("op") == "upload_video":
        raise reconcile([row["media_id"]] if row.get("media_id") else [])
    return row.get("source_sig") == source


def _stamp(path: Path) -> str | None:
    if not path.is_file():
        return None
    stat = path.stat()
    return _digest([str(path.resolve()), stat.st_size, stat.st_mtime_ns]) if stat.st_size else None


class RenderCheckpoint:
    def __init__(self, step: Row, count: int, signature: str, save: Callable[[Row], None]):
        self.step = step
        self.count = count
        self.signature = signature
        self.save = save
        self.record: Row = {"fingerprint": signature, "op": step["op"], "state": "uncertain",
                            "attempt_id": uuid4().hex}

    def begin(self) -> None:
        # Written before dispatch. An interruption inside the SDK leaves a durable stop.
        self.save(self.record)

    def settled(self, details: Row) -> None:
        ids = details["settled_media_ids"]
        completed = details.get("completed_media_ids", [])
        state = settled_outcome(ids, self.count, details.get("failed_media_ids", []), completed)
        self.record.update(media_ids=ids, state=state, completed_media_ids=completed,
                           failed_media_ids=details.get("failed_media_ids", []))

    def accepted(self, items: list[MediaItem]) -> None:
        ids = [item.id for item in items]
        complete = (len(set(ids)) == len(ids) == self.count and all(ids)
                    and all(item.status == "completed" for item in items))
        self.settled({"settled_media_ids": ids,
                      "failed_media_ids": [m.id for m in items if m.status == "failed"],
                      "completed_media_ids": [m.id for m in items if m.status == "completed"]})
        self.record.update(media_id=ids[0] if ids else None, files={})
        if complete:
            self.record["state"] = "completed"
        self.save(self.record)

    def reuse(self, old: Row | None) -> bool:
        if old is None:
            return False
        if not isinstance(old, dict) or old.get("state") != "completed":
            raise reconcile(old.get("media_ids") if isinstance(old, dict) else None)
        if old.get("fingerprint") != self.signature:
            return False
        ids = old.get("media_ids")
        if not isinstance(ids, list) or not ids or not all(ids) or len(set(ids)) != len(ids):
            raise reconcile()
        if len(ids) != self.count and not (old.get("accepted_partial") is True and len(ids) < self.count):
            raise reconcile()
        self.record = old
        return True

    def target(self, position: int) -> Path | None:
        output = self.step.get("output")
        if not output:
            return None
        path = Path(output).expanduser()
        return path if path.is_dir() else output_file_at(path, position)

    async def deliver(self, client: Callable[[], Awaitable[FlowClient]],
                      items: list[MediaItem] | None = None) -> list[Row]:
        rows = []
        for i, mid in enumerate(self.record["media_ids"]):
            item = items[i] if items is not None else None
            row = item.to_dict() if item else {"id": mid, "status": "completed"}
            if self.step.get("download"):
                await self._download(client, item, mid, i + 1, row)
            rows.append(row)
        return rows

    async def _download(self, client: Callable[[], Awaitable[FlowClient]],
                        item: MediaItem | None, mid: str, position: int, row: Row) -> None:
        target = self.target(position)
        files = self.record.setdefault("files", {})
        if target and files.get(mid) and files[mid] == _stamp(target):
            row["saved_path"] = str(target)
            return
        if item is None:
            item = await (await client()).get_media(mid)
            if item.id != mid or not item.download_url:
                raise reconcile(self.record["media_ids"])
        if item.download_url:
            path = await (await client()).download_media(item, output_path=target)
            row["saved_path"] = str(path)
            files[mid] = _stamp(Path(path))
            self.save(self.record)
