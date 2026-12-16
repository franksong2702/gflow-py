"""Explicit reconciliation of named plans, without submission."""
from __future__ import annotations

from ._batch import BatchStore, Row, output_kind
from ._batch_engine import Driver
from ._batch_resolution import check_action, check_outputs
from ._stats import event
from .exceptions import NotFoundError, ValidationError


def _blocked(record: Row, step_id: str, revision: int) -> Row:
    if revision != record["revision"]:
        raise ValidationError("Stale revision. Read flow_batch_status first.")
    step = next((s for s in record["steps"] if s["status"] != "completed"), None)
    if not step or step["step_id"] != step_id:
        raise ValidationError("Only the current blocked step can be resolved.")
    return step


def _invalidate_dependents(rows: list[Row], step_id: str) -> None:
    affected = {step_id}
    for row in rows:
        if affected.intersection(row["dependencies"]):
            affected.add(row["step_id"])
            _reset(row)


def _reset(row: Row) -> None:
    for field in ("frame_checks", "job_id", "idempotency_key", "accepted_partial", "failed_media_ids", "completed_media_ids"):
        row.pop(field, None)
    row.update(status="pending", media_ids=[])


async def apply_resolution(
    driver: Driver, project_id: str, row: Row, used: set[str], action: str,
    media_ids: list[str] | None, accept_partial: bool,
) -> None:
    check_action(row["status"], action)
    if action == "found":
        ids = media_ids or []
        if not isinstance(project_id, str) or not project_id.strip() or project_id == "_active_":
            raise ValidationError("Cannot verify results without a recorded project ID.")
        check_outputs(ids, row["count"], accept_partial, used)
        await driver.verify(project_id, output_kind(row["op"]), ids)
        row.pop("failed_media_ids", None)
        row.pop("completed_media_ids", None)
        row.update(status="completed", media_ids=ids, accepted_partial=len(ids) < row["count"])
    else:
        if media_ids is not None or accept_partial:
            raise ValidationError("Only found accepts media_ids or accept_partial.")
        if row.get("completed_media_ids"):
            raise ValidationError("Successful media are recorded. Verify them with found before continuing.")
        _reset(row)
        row["attempt"] = row.get("attempt", 0) + 1


async def resolve(
    driver: Driver, store: BatchStore, project_id: str, step_id: str,
    expected_revision: int, action: str, media_ids: list[str] | None, accept_partial: bool,
) -> Row:
    record = store.load()
    if not record:
        raise NotFoundError("No batch for this profile, project and key.")
    if record.get("executor"):
        raise ValidationError("Cannot resolve a web batch through the SDK.")
    if record.get("cancelled"):
        raise ValidationError("Reopen the cancelled batch before resolving.")
    row = _blocked(record, step_id, expected_revision)
    if row["status"] == "submitting":
        driver.check_orphan(row)
    job_id = row.get("job_id")
    store.note_settlement(record, row, resolved=True)
    used = {mid for other in record["steps"] if other is not row for mid in other["media_ids"]}
    await apply_resolution(driver, project_id, row, used, action, media_ids, accept_partial)
    _invalidate_dependents(record["steps"], step_id)
    record["revision"] += 1
    store.save(record, resolution=True)
    event(store.profile, "resolved_" + action)
    if job_id:
        driver.release(job_id)
    return store.status()
