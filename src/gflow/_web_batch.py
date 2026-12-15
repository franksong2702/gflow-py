"""Private web execution contract. No live adapter and no fallback to the SDK.

Only a direct, click-scoped receipt can bind an output. The local attempt token
correlates adapter callbacks; a card search must never manufacture a receipt.
The caller holds the regular per-plan lock across each advance.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol
from uuid import UUID, uuid4

from ._batch import BatchStore, Row, digest, plan_steps, revise
from ._batch_budget import configure, reserve_estimate
from ._batch_lock import exclusive
from ._mcp_pause import capture_risk, check_profile
from .exceptions import CreditCapExceededError, GFlowError, RiskChallengedError, ValidationError
from .media_inspect import inspect_media
from .paths import _atomic_write_json

EXECUTOR = "web-v1"


@dataclass(frozen=True)
class Intent:
    attempt: str
    project: str
    fingerprint: str
    credits: int


@dataclass(frozen=True)
class Receipt:
    intent: Intent
    media_id: str


@dataclass(frozen=True)
class Artifact:
    """Digest from the bound result, independent of the subsequent download."""

    receipt: Receipt
    sha256: str


class Page(Protocol):
    """Prepare reads the actual controls. Click rechecks them before dispatch."""

    async def prepare(self, project: str, step: Row) -> Intent: ...
    async def click(self, expected: Intent) -> Receipt | None: ...
    async def ready(self, receipt: Receipt) -> Artifact | Literal["pending"] | None: ...
    async def download(self, receipt: Receipt, destination: Path) -> Receipt: ...


@dataclass(frozen=True)
class WebDriver:
    page: Page
    expected_credits: int


def _valid_id(value: str) -> bool:
    try:
        return (
            isinstance(value, str)
            and str(UUID(value)) == value
            and UUID(value).int != 0
        )
    except ValueError:
        return False


def _inputs(step: Row) -> list[str]:
    ids = [step[key] for key in ("base_image", "start_frame", "end_frame") if key in step]
    return [value.lower() for value in ids + step.get("refs", [])]


def _plan(steps: list[Row], old: Row | None, revision: int | None) -> Row:
    if len(steps) != 1 or not isinstance(steps[0], dict):
        raise ValidationError("The web experiment requires one step.")
    step = steps[0]
    plan = plan_steps(steps, old)
    if "expected_quote" in step or step.get("aspect_ratio") != "9:16":
        raise ValidationError("Web shots require a visual price check and portrait framing.")
    if step["op"] == "generate_image":
        if step.get("model") != "3" or not _inputs(step):
            raise ValidationError("Select Nano Banana 3 with existing reference images.")
    elif not (
        step["op"] == "generate_video"
        and step.get("model") == "omni"
        and step.get("resolution") == "720p"
        and step.get("start_frame")
        and not step.get("refs")
        and type(step.get("duration")) is int
        and 3 <= step["duration"] <= (10 if "end_frame" in step else 15)
    ):
        raise ValidationError("Unsupported web video settings.")
    if plan[0]["count"] != 1 or (
        old and old["steps"][0]["fingerprint"] != plan[0]["fingerprint"]
    ):
        raise ValidationError("Only a single immutable web output is supported.")
    record = revise(plan, old, revision)
    # Derive inspection settings from the fingerprint-checked plan on every resume.
    record["steps"][0]["web_seconds"] = step.get("duration")
    return record


def _stop(store: BatchStore, record: Row) -> None:
    record["steps"][0].update(status="uncertain", phase="reconcile")
    store.save(record)


def _pending(store: BatchStore) -> Path:
    # One durable owner per project. Never derive project membership from the
    # checkpoint filename (it hashes profile, project AND batch key).
    return store.path.parent / (".web-" + digest(store.project_id) + ".pending")


def check_new_batch(store: BatchStore) -> None:
    try:
        _pending(store).lstat()
    except FileNotFoundError:
        return
    except OSError:
        raise GFlowError(
            "Cannot verify web reservations.",
            charged="no",
            retriable=False,
            next_action="wait",
        ) from None
    raise GFlowError(
        "Check the existing web batch before starting another in this project.",
        charged="no",
        retriable=False,
        next_action="reconcile",
    )


def _guard(store: BatchStore) -> tuple[list[str], str | None] | None:
    path = _pending(store)
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise ValueError
    data = json.loads(path.read_text(encoding="utf-8"))
    media = None
    if isinstance(data, dict):
        owner, media = data.get("owner"), data.get("media")
        if not isinstance(media, str) or not _valid_id(media) or data.get("checksum") != digest([owner, media]):
            raise ValueError
    else:
        owner = data  # Original two-element guard, without a receipt.
    if not (
        isinstance(owner, list)
        and len(owner) == 2
        and isinstance(owner[0], str)
        and re.fullmatch(r"[a-f0-9]{64}", owner[0])
        and _valid_id(owner[1])
    ):
        raise ValueError
    return owner, media


def _owner(store: BatchStore) -> list[str] | None:
    guard = _guard(store)
    return guard[0] if guard else None


def journal_receipt(store: BatchStore, receipt: Receipt) -> None:
    """Record the verified acknowledgment before yielding to browser cleanup."""
    owner = [store.identity, receipt.intent.attempt]
    media = receipt.media_id
    if (_guard(store) != (owner, None) or receipt.intent.project != store.project_id
            or not _valid_id(media)):
        raise ValidationError("Mismatched web receipt.")
    _atomic_write_json(_pending(store), dict(owner=owner, media=media,
                       checksum=digest([owner, media])), durable=True)


def _recover_receipt(store: BatchStore, record: Row, step: Row) -> None:
    row = record["steps"][0]
    if (record.get("cancelled") or row["status"] != "uncertain"
            or row["phase"] != "reconcile" or row["media_ids"]):
        return
    with exclusive(store.path.parent / "web-profile"):
        try:
            guard = _guard(store)
        except (OSError, ValueError, RecursionError):
            return
        if not guard or guard[0] != [store.identity, row["click_id"]]:
            return
        media = guard[1]
        if media and media not in _inputs(step):
            check_profile(store.profile, render=True)
            row.update(status="running", phase="awaiting_result", media_ids=[media])
            store.save(record)


def _finish(store: BatchStore, record: Row) -> None:
    # A verified output stays verified even if project cleanup needs repair.
    try:
        if _owner(store) == [store.identity, record["steps"][0]["click_id"]]:
            _pending(store).unlink()
    except (OSError, ValueError, RecursionError):
        record["guard_warning"] = "restore_project_guard"
        store.save(record)
    else:
        if record.pop("guard_warning", None):
            store.save(record)


def reconcile_web(
    store: BatchStore, revision: int, attempt: str, *, confirm: bool
) -> Row:
    """Archive a manually reviewed attempt. Never refund, adopt, or resubmit."""
    with exclusive(store.path), exclusive(store.path.parent / "web-profile"):
        record = store.load()
        if not record or record.get("executor") != EXECUTOR or record.get("cancelled"):
            raise ValidationError("Expected an open web batch.")
        row = record["steps"][0]
        if (
            confirm is not True
            or type(revision) is not int
            or revision != record["revision"]
            or not _valid_id(attempt)
            or row.get("click_id") != attempt
        ):
            raise ValidationError(
                "Confirm the current revision and click ID after manual review."
            )
        state = (row["status"], row["phase"])
        closed = state == ("failed", "closed_by_operator")
        if not closed and state not in {
            ("uncertain", "reconcile"),
            ("failed", "invalid_artifact"),
            ("running", "inspect_pending"),
        }:
            raise ValidationError("Only unresolved or invalid outputs can be closed.")
        try:
            guard = _guard(store)
            if guard and guard[1] and not row["media_ids"]:
                raise ValidationError("Resume the journaled receipt before closing.")
            owner = guard[0] if guard else None
        except (OSError, ValueError, RecursionError):
            raise GFlowError(
                "Restore the project guard before closing.",
                retriable=False,
                next_action="reconcile",
            ) from None
        interrupted = (owner is None and row.get("transport") == "extension"
                       and row.get("before_permit") is True and not row.get("click_reported")
                       and not row["media_ids"] and state == ("uncertain", "reconcile"))
        if not interrupted and owner != [store.identity, attempt]:
            raise GFlowError(
                "Missing or different project guard.",
                retriable=False,
                next_action="reconcile",
            )
        if not closed:
            row.update(
                status="failed", phase="closed_by_operator", closed_from=row["phase"]
            )
            record["revision"] += 1
            store.save(record, resolution=True)
        _finish(store, record)
        return store.status()


@contextmanager
def _web_errors(*, dispatched: bool) -> Iterator[None]:
    charge = "maybe" if dispatched else "no"
    action = "reconcile" if dispatched else "wait"
    try:
        yield
    except RiskChallengedError:
        raise RiskChallengedError(
            "Web execution paused.", charged=charge, next_action=action
        ) from None
    except ValidationError:
        if not dispatched:
            raise ValidationError(
                "Cannot verify web settings, assets or budget."
            ) from None
        raise GFlowError(
            "Could not validate web output. Inspect the saved state.",
            retriable=False,
            charged=charge,
            next_action=action,
        ) from None
    except Exception:
        raise GFlowError(
            "Web operation interrupted. Inspect the saved state.",
            retriable=False,
            charged=charge,
            next_action=action,
        ) from None


async def _prepare(
    driver: WebDriver, store: BatchStore, record: Row, project: str, step: Row
) -> Intent:
    row = record["steps"][0]
    observed = await driver.page.prepare(project, dict(step))
    cost = driver.expected_credits
    if (
        type(cost) is not int
        or cost < 0
        or type(observed.credits) is not int
        or observed != Intent("", project, row["fingerprint"], cost)
    ):
        raise ValidationError("Cannot confirm the web settings and total price.")
    check_profile(store.profile, render=True)
    reserve_estimate(record, row, step["model"], cost)
    attempt = str(uuid4())
    intent = Intent(attempt, project, row["fingerprint"], cost)
    # The first durable state is already non-replayable, even if killed before click.
    row.update(
        status="uncertain",
        phase="reconcile",
        transport="web",
        click_id=attempt,
        quoted_credits=cost,
    )
    store.save(record, start=True)
    _atomic_write_json(_pending(store), [store.identity, attempt], durable=True)
    check_profile(store.profile, render=True)
    return intent


async def _submit(
    driver: WebDriver, store: BatchStore, record: Row, project: str, step: Row
) -> None:
    check_new_batch(store)
    row = record["steps"][0]
    with _web_errors(dispatched=False):
        try:
            intent = await _prepare(driver, store, record, project, step)
        except (ValidationError, CreditCapExceededError):
            discard = getattr(driver.page, "discard", None)
            if discard and "click_id" not in row:
                await discard()
            raise
    with _web_errors(dispatched=True):
        reply = await driver.page.click(intent)
    if not reply or reply.intent != intent or not _valid_id(reply.media_id):
        return
    if reply.media_id in _inputs(step):
        return
    row.update(status="running", phase="awaiting_result", media_ids=[reply.media_id])
    with _web_errors(dispatched=True):
        store.save(record)


def _checksum(path: Path) -> str:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValidationError("Invalid web output.")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class _InvalidArtifact(ValidationError):
    pass


def _target(store: BatchStore, row: Row) -> Path:
    if row["op"] == "generate_image":
        return store.path.with_suffix(".jpg" if row.get("web_mime") == "image/jpeg" else ".png")
    return store.path.with_suffix(".mp4")


def _verify(path: Path, seconds: int | None) -> str | None:
    info = inspect_media(path)
    if seconds is None:
        if (info["kind"] != "image" or info["mime_type"] not in ("image/png", "image/jpeg")
                or abs(info["width"] / info["height"] - 9 / 16) > 0.01):
            raise _InvalidArtifact("Expected a portrait PNG or JPEG.")
        return info["mime_type"]
    if (
        info["kind"] != "video"
        or (info["width"], info["height"]) != (720, 1280)
        or abs((info["duration_seconds"] or 0) - seconds) > 0.1
    ):
        raise _InvalidArtifact("Unexpected web video dimensions or duration.")


async def _inspect_bound(path: Path, store: BatchStore, record: Row) -> bool:
    row = record["steps"][0]
    try:
        mime = await asyncio.to_thread(_verify, path, row["web_seconds"])
        if row["web_seconds"] is None and mime:
            if row.get("web_mime", mime) != mime:
                raise _InvalidArtifact("Web image format changed.")
            if path == _target(store, row) and (path.suffix == ".jpg") != (mime == "image/jpeg"):
                raise _InvalidArtifact("Unexpected image extension.")
            row["web_mime"] = mime
    except _InvalidArtifact:
        row.update(status="failed", phase="invalid_artifact")
        store.save(record)
        return False
    except (ValidationError, OSError):
        # A missing probe is not evidence of foreign or invalid media.
        row.update(status="running", phase="inspect_pending")
        store.save(record)
        raise
    return True


async def _publish(
    page: Page, store: BatchStore, record: Row, receipt: Receipt, target: Path
) -> bool:
    row = record["steps"][0]
    temp = target.with_suffix(f".{row['click_id']}.partial{target.suffix}")
    cached = row["phase"] == "inspect_pending" and temp.exists()
    keep = False
    try:
        if not cached:
            temp.unlink(missing_ok=True)
            if await page.download(receipt, temp) != receipt:
                _stop(store, record)
                return False
        if await asyncio.to_thread(_checksum, temp) != row.get("sha256"):
            _stop(store, record)
            return False
        keep = True
        valid = await _inspect_bound(temp, store, record)
        keep = False
        if not valid:
            return False
        actual = _target(store, row)
        if target != actual:
            # Remember the sniffed extension before publication, including a crash after link().
            store.save(record)
        try:
            os.link(temp, actual)
        except FileExistsError:
            row.update(status="failed", phase="file_conflict")
            store.save(record)
            return False
        return True
    finally:
        if not keep:
            temp.unlink(missing_ok=True)


async def _download(
    page: Page, store: BatchStore, record: Row, receipt: Receipt
) -> None:
    row = record["steps"][0]
    target = _target(store, row)
    if target.exists() or target.is_symlink():
        try:
            checksum = await asyncio.to_thread(_checksum, target)
        except ValidationError:
            checksum = None
        if not checksum or checksum != row.get("sha256"):
            row.update(status="failed", phase="file_conflict")
            store.save(record)
            return
        if not await _inspect_bound(target, store, record):
            return
    else:
        if not await _publish(page, store, record, receipt, target):
            return
    row.update(status="completed", phase="verified")
    store.save(record)
    _finish(store, record)


async def _resume(page: Page, store: BatchStore, record: Row, project: str) -> None:
    row = record["steps"][0]
    intent = Intent(
        row["click_id"],
        project,
        row["fingerprint"],
        row["quoted_credits"],
    )
    if len(row["media_ids"]) != 1 or not _valid_id(row["media_ids"][0]):
        _stop(store, record)
        return
    receipt = Receipt(intent, row["media_ids"][0])
    if row["phase"] == "awaiting_result":
        ready = await page.ready(receipt)
        if ready == "pending":
            return
        if (
            not isinstance(ready, Artifact)
            or ready.receipt != receipt
            or not re.fullmatch(r"[a-f0-9]{64}", ready.sha256)
        ):
            _stop(store, record)
            return
        row["sha256"] = ready.sha256
        row["phase"] = "download_pending"
        store.save(record)
        return
    if row["phase"] == "verified" and not _target(store, row).exists():
        row.update(status="running", phase="download_pending")
        store.save(record)
    if row["phase"] in (
        "download_pending",
        "verified",
        "file_conflict",
        "inspect_pending",
    ):
        await _download(page, store, record, receipt)
        return
    _stop(store, record)


def _check_checkpoint(store: BatchStore, project: str, old: Row | None) -> None:
    if project != store.project_id:
        raise ValidationError("Web project does not match the checkpoint.")
    if old and old.get("executor") != EXECUTOR:
        raise ValidationError("Cannot switch a saved batch to web execution.")
    if old and not _valid_id(old["steps"][0].get("click_id", "")):
        raise ValidationError("Web checkpoint has no valid attempt identifier.")


def _can_resume(record: Row) -> bool:
    row = record["steps"][0]
    return not record.get("cancelled") and (
        row["status"] in ("running", "completed")
        or (row["status"] == "failed" and row["phase"] == "file_conflict")
    )


async def advance_web(
    driver: WebDriver,
    store: BatchStore,
    project: str,
    steps: list[Row],
    old: Row | None,
    resume: bool,
    revision: int | None,
    cap: int | None,
) -> Row:
    _check_checkpoint(store, project, old)
    record = _plan(steps, old, revision)
    configure(record, cap, new=old is None)
    if "budget" not in record:
        raise ValidationError("Web generation requires an explicit budget.")
    if old and (not resume or not _can_resume(old)):
        if resume:
            _recover_receipt(store, record, steps[0])
        return store.status()
    record["executor"] = EXECUTOR
    with exclusive(store.path.parent / "web-profile"), capture_risk(store.profile):
        check_profile(store.profile, render=True)
        if old:
            with _web_errors(dispatched=True):
                await _resume(driver.page, store, record, project)
        else:
            await _submit(driver, store, record, project, steps[0])
    return store.status()
