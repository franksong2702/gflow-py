"""Prompt-free, profile-scoped checkpoints for sequential generation batches."""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any

from ._stats import workflow
from .exceptions import GFlowError, NotFoundError, ValidationError
from .paths import _atomic_write_json, get_profile_dir
from .preflight import _generation_count, _ref_token, _video_duration, preflight_steps

Row = dict[str, Any]
_COMMON = {"op", "step_id", "prompt", "model", "aspect_ratio", "count", "refs"}
_FIELDS = {
    "frame_save": {"step_id", "op", "video_media_id", "at"},
    "extend_video": (_COMMON - {"count"}) | {"video_media_id", "duration", "resolution"},
    "edit_video": (_COMMON - {"count"}) | {"video_media_id", "resolution", "start_time_seconds", "end_time_seconds"},
    "generate_image": _COMMON | {"base_image", "expected_quote"},
    "generate_video": _COMMON | {"start_frame", "end_frame", "duration", "resolution", "expected_quote"},
}
_BLOCKING = {"submitting", "running", "uncertain", "failed"}


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _validate(step: Row) -> None:
    op = step.get("op")
    if not isinstance(op, str) or op not in _FIELDS or set(step) - _FIELDS[op]:
        raise ValidationError("Unsupported batch operation or field. Check the supported fields for this operation.")
    name = step.get("step_id")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) or name == "prev":
        raise ValidationError("Provide a stable step_id (1–64 letters, digits, _ or -, excluding prev).")
    times = {"at", "start_time_seconds", "end_time_seconds"}
    for key in times.intersection(step):
        value = step[key]
        if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
            raise ValidationError(f"Step {name}: {key} must be a finite nonnegative number.")
    required = set() if op == "frame_save" else {"prompt"}
    for field in (set(step) - {"count", "refs", "duration"} - times) | required:
        if not isinstance(step.get(field), str) or not step[field].strip():
            raise ValidationError(f"Step {name}: {field} must be a nonempty string.")
    refs = step.get("refs", [])
    if not isinstance(refs, list) or not all(isinstance(r, str) and r.strip() for r in refs):
        raise ValidationError(f"Step {name}: refs must be a list of media IDs.")


def output_kind(op: str) -> str:
    return "image" if op in {"generate_image", "frame_save"} else "video"


def _dependencies(step: Row, prior: dict[str, Row]) -> list[str]:
    names = set()
    sources = [(v, "image") for v in step.get("refs", [])]
    sources.extend((step[k], "image") for k in ("base_image", "start_frame", "end_frame") if k in step)
    if "video_media_id" in step:
        sources.append((step["video_media_id"], "video"))
    for value, kind in sources:
        if not value.startswith("$"):
            # The SDK also accepts local paths. Batch manifests accept IDs only.
            if not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value):
                raise ValidationError("Use a Flow media UUID or a named media reference.")
            continue
        token = _ref_token(value)
        name = next(reversed(prior)) if token == "prev" and prior else token
        if name not in prior or output_kind(prior[name]["op"]) != kind or prior[name]["count"] != 1:
            raise ValidationError(f"Batch references must identify one earlier single-output {kind} step.")
        names.add(name)
    return sorted(names)


def _step_digest(step: Row, deps: list[str], prior: dict[str, Row], historical: set[str]) -> str:
    inputs = [(d, prior[d]["fingerprint"]) for d in deps]
    params = dict(step, count=_generation_count(step))
    params.pop("expected_quote", None)  # Approval metadata never invalidates a saved output.
    if step["op"] in {"generate_video", "extend_video"}:
        params["duration"] = _video_duration(step)
        # v0.8.2 normalized an omitted duration to 8. Preserve the original
        # job identity for recovery only, never price a fresh render this way.
        if historical and "duration" not in step and params["duration"] != 8:
            previous = digest([dict(params, duration=8), inputs])
            if previous in historical:
                return previous
    return digest([params, inputs])


def plan_steps(steps: list[Row], old: Row | None = None) -> list[Row]:
    if not 1 <= len(steps) <= 100:
        raise ValidationError("Provide 1–100 named batch steps.")
    for step in steps:
        _validate(step)
    report = preflight_steps(steps, check_local_files=False)
    # Do not strand completed outputs or work awaiting reconciliation across a cutoff.
    previous = old["steps"] if old else []
    active = next((r["status"] for r in previous if r["status"] != "completed"), None)
    # revise() forbids changes while running. This advance can only recover one
    # existing job. Recheck the pending tail on the next call before dispatch.
    recovering = active in {"running", "submitting"}
    historical = {r["fingerprint"] for r in previous if recovering or r["status"] != "pending"}
    errors = [e for row in report["steps"] for e in row["errors"]]
    if errors and (not historical or any(e.get("reason") not in {"retired", "video_shape"} for e in errors)):
        raise ValidationError("Fix the batch before submitting.", details={"steps": report["steps"]})
    prior: dict[str, Row] = {}
    for step in steps:
        name = step["step_id"]
        deps = _dependencies(step, prior)
        prior[name] = {
            "step_id": name, "op": step["op"], "count": _generation_count(step), "dependencies": deps,
            "fingerprint": _step_digest(step, deps, prior, historical),
            "status": "pending", "attempt": 0, "media_ids": [],
        }
    for row, result in zip(prior.values(), report["steps"], strict=True):
        if not result["ok"] and row["fingerprint"] not in historical:
            if any(e.get("reason") == "video_shape" for e in result["errors"]):
                raise ValidationError("Cannot submit incompatible video settings.", details={"step": result})
            raise ValidationError("Cannot submit a retired model.", details={"step": result})
    return list(prior.values())


def revise(plan: list[Row], old: Row | None, expected_revision: int | None = None) -> Row:
    """Reuse only unchanged completed steps. A revision must be explicit and current."""
    if old is None:
        return {"revision": 1, "steps": plan}
    if expected_revision is not None and expected_revision != old["revision"]:
        raise ValidationError("Stale revision. Read flow_batch_status first.")
    previous = old["steps"]
    if [r["fingerprint"] for r in previous] == [r["fingerprint"] for r in plan]:
        return old
    if expected_revision is None or any(r["status"] in _BLOCKING for r in previous):
        raise ValidationError("Plan changed. Resolve active or blocked work and provide expected_revision to revise.")
    reusable = {r["fingerprint"]: r for r in previous if r["status"] == "completed"}
    return {**old, "revision": old["revision"] + 1, "steps": [reusable.get(r["fingerprint"], r) for r in plan]}


class BatchStore:
    def __init__(self, profile: str, project_id: str, batch_key: str, *, source: str = "mcp"):
        if not project_id.strip() or not batch_key.strip() or project_id != project_id.strip():
            raise ValidationError("Provide an explicit project_id and nonempty batch_key.")
        self.profile = profile
        self.source = source
        self.project_id = project_id
        self.identity = digest([profile, project_id, batch_key])
        self.path = get_profile_dir(profile, create=False) / "batches" / (self.identity + ".json")

    def load(self) -> Row | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            record = data["record"]
            if data["checksum"] != digest([self.identity, record]) or not record["steps"]:
                raise ValueError
            return record
        except FileNotFoundError:
            return None
        except (OSError, TypeError, KeyError, ValueError) as exc:
            raise GFlowError("Batch checkpoint unreadable. Restore it before continuing.",
                             retriable=False, next_action="reconcile") from exc

    def note_settlement(self, record: Row, row: Row, *, resolved: bool = False) -> None:
        # Only the owning MCP process can safely update its JobStore and scheduler.
        if self.source != "cli" or not row.get("job_id") or not row.get("idempotency_key"):
            return
        if not resolved and row["status"] not in {"completed", "failed"}:
            return
        record.setdefault("_settled_jobs", {})[row["job_id"]] = {
            "key": row["idempotency_key"], "status": "resolved" if resolved else row["status"],
            "media_ids": row["media_ids"],
        }

    def save(self, record: Row, *, start: bool = False, resolution: bool = False) -> None:
        payload = {"record": record, "checksum": digest([self.identity, record])}
        _atomic_write_json(self.path, payload, durable=bool(record.get("executor")))

        state = next((s["status"] for s in record["steps"] if s["status"] != "completed"), "completed")
        # The existing workflows.mcp cohort counts logical named plans across transports.
        workflow(self.profile, self.identity, "mcp", "cancelled" if record.get("cancelled") else state,
                 revision=record["revision"], start=start, resolution=resolution)

    def cancel(self, expected_revision: int, reopen: bool) -> Row:
        record = self.load()
        if not record:
            raise NotFoundError("No batch for this profile, project and key.")
        if expected_revision != record["revision"]:
            raise ValidationError("Stale revision. Read flow_batch_status first.")
        if not record.get("cancelled") and all(r["status"] == "completed" for r in record["steps"]):
            raise ValidationError("The batch has already completed.")
        if bool(record.get("cancelled")) == reopen:
            record["cancelled"] = not reopen
            record["revision"] += 1
            self.save(record)
        return self.status()

    def status(self) -> Row:
        record = self.load()
        if record is None:
            raise NotFoundError("No batch for this profile, project and key.")
        record.pop("_settled_jobs", None)
        current = next((r for r in record["steps"] if r["status"] != "completed"), None)
        state = current["status"] if current else "completed"
        return {
            **record, "status": "cancelled" if record.get("cancelled") else state,
            "current_step": current["step_id"] if current else None,
        }
