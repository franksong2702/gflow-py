"""Prompt-free, profile-scoped checkpoints for sequential MCP generation batches."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from ..exceptions import GFlowError, NotFoundError, ValidationError
from ..paths import _atomic_write_json, get_profile_dir
from ..preflight import _generation_count, _ref_token, _video_duration, preflight_steps

Row = dict[str, Any]
_COMMON = {"op", "step_id", "prompt", "model", "aspect_ratio", "count", "refs"}
_FIELDS = {
    "generate_image": _COMMON | {"base_image"},
    "generate_video": _COMMON | {"start_frame", "end_frame", "duration", "resolution"},
}
_BLOCKING = {"submitting", "running", "uncertain", "failed"}


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _validate(step: Row) -> None:
    op = step.get("op")
    if not isinstance(op, str) or op not in _FIELDS or set(step) - _FIELDS[op]:
        raise ValidationError("Unsupported batch operation or field. Use named image/video steps only.")
    name = step.get("step_id")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) or name == "prev":
        raise ValidationError("Provide a stable step_id (1–64 letters, digits, _ or -, excluding prev).")
    for field in (set(step) - {"count", "refs", "duration"}) | {"prompt"}:
        if not isinstance(step.get(field), str) or not step[field].strip():
            raise ValidationError(f"Step {name}: {field} must be a nonempty string.")
    refs = step.get("refs", [])
    if not isinstance(refs, list) or not all(isinstance(r, str) and r.strip() for r in refs):
        raise ValidationError(f"Step {name}: refs must be a list of media IDs.")


def _dependencies(step: Row, prior: dict[str, Row]) -> list[str]:
    names = set()
    for value in [*step.get("refs", []), *(step[k] for k in ("base_image", "start_frame", "end_frame") if k in step)]:
        if not value.startswith("$"):
            # The SDK also accepts local paths. Batch manifests accept IDs only.
            if not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value):
                raise ValidationError("Use a Flow media UUID or a named image reference.")
            continue
        token = _ref_token(value)
        name = next(reversed(prior)) if token == "prev" and prior else token
        if name not in prior or prior[name]["op"] != "generate_image" or prior[name]["count"] != 1:
            raise ValidationError("Batch references must identify one earlier single-output image step.")
        names.add(name)
    return sorted(names)


def plan_steps(steps: list[Row]) -> list[Row]:
    if not 1 <= len(steps) <= 100:
        raise ValidationError("Provide 1–100 named batch steps.")
    for step in steps:
        _validate(step)
    report = preflight_steps(steps, check_local_files=False)
    if not report["ok"]:
        raise ValidationError("Fix the batch before submitting.", details={"steps": report["steps"]})
    prior: dict[str, Row] = {}
    for step in steps:
        name = step["step_id"]
        deps = _dependencies(step, prior)
        params = dict(step, count=_generation_count(step))
        if step["op"] == "generate_video":
            params["duration"] = _video_duration(step)
        prior[name] = {
            "step_id": name, "op": step["op"], "count": params["count"], "dependencies": deps,
            "fingerprint": digest([params, [(d, prior[d]["fingerprint"]) for d in deps]]),
            "status": "pending", "attempt": 0, "media_ids": [],
        }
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
    def __init__(self, profile: str, project_id: str, batch_key: str):
        if not project_id.strip() or not batch_key.strip() or project_id != project_id.strip():
            raise ValidationError("Provide an explicit project_id and nonempty batch_key.")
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

    def save(self, record: Row) -> None:
        _atomic_write_json(self.path, {"record": record, "checksum": digest([self.identity, record])})

    def status(self) -> Row:
        record = self.load()
        if record is None:
            raise NotFoundError("No batch for this profile, project and key.")
        current = next((r for r in record["steps"] if r["status"] != "completed"), None)
        return {
            **record, "status": current["status"] if current else "completed",
            "current_step": current["step_id"] if current else None,
        }
