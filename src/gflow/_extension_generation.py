"""One explicitly approved browser click. Never infer an output from card order."""
from __future__ import annotations

import math
import re
import time
from typing import Any
from uuid import uuid4

from . import _daily_budget, _pacing
from ._batch import BatchStore, Row, digest
from ._batch_budget import configure, reserve_estimate
from ._batch_lock import exclusive
from ._budget import resolve_max_credits
from ._mcp_pause import capture_risk, check_profile
from ._web_batch import EXECUTOR, _pending, _valid_id, check_new_batch
from .exceptions import GFlowError, RiskChallengedError, ValidationError
from .paths import _atomic_write_json


def validate_shot(task: Row) -> None:
    key, prompt = task.get("key"), task.get("prompt")
    if (task.get("confirm") is not True or not isinstance(key, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", key)):
        raise ValidationError("Explicit confirmation and a stable shot key are required.")
    if not isinstance(prompt, str) or not prompt.strip() or "\x00" in prompt or len(prompt.encode()) > 4096:
        raise ValidationError("Supply a nonempty UTF-8 prompt of at most 4096 bytes on stdin.")
    cap, cost = task.get("cap"), task.get("credits")
    limit = resolve_max_credits()
    if (type(cap) is not int or type(cost) is not int or not 0 <= cost <= cap <= 2**53 - 1
            or (limit is not None and cost > limit)):
        raise ValidationError("Expected price exceeds the approved limit.")
    if any("…" in name or not name.isprintable() for name in task["assets"]):
        raise ValidationError("Use complete visible asset names.")


def _write_gap(sent: Any) -> float:
    """Chrome starts the host, so the caller's GFLOW_MIN_MUTATION_INTERVAL arrives with the request."""
    known = type(sent) in (int, float) and math.isfinite(sent) and sent >= 0
    return _pacing.jittered(sent if known else _pacing.resolve_interval())


def uncertain() -> GFlowError:
    return GFlowError("Submission cannot be ruled out. Inspect this shot key and Flow before continuing.",
                      retriable=False, charged="maybe", next_action="reconcile")


class Shot:
    def __init__(self, profile: str, task: Row):
        validate_shot(task)
        self.store = BatchStore(profile, task["project"], task["key"], source="cli")
        self.cost = task["credits"]
        self.cap = task["cap"]
        self.video = task.get("duration") is not None
        self.fingerprint = digest(["extension-v1", task["prompt"], task["assets"],
                                   task.get("duration"), self.cost, self.cap])
        self.inputs = task.get("story_ids")
        self.tagged = bool(re.fullmatch(r"[0-9a-f]{32}", str(task.get("story_tag")))
                           and task["prompt"].endswith("\n[Shot ID: " + str(task.get("story_tag")) + "]"))
        if self.inputs is not None:
            self.fingerprint = digest([self.fingerprint, self.inputs, self.tagged])
        self.gap = _write_gap(task.get("interval"))
        self.reserved = False
        self.granted = False
        self.noted = False
        self.quote_deadline = float("inf")

    def initial_record(self) -> Row:
        attempt = str(uuid4())
        row = dict(step_id="shot", count=1, fingerprint=self.fingerprint, media_ids=[],
                   op="generate_video" if self.video else "generate_image",
                   status="uncertain", phase="reconcile", transport="extension",
                   click_id=attempt, quoted_credits=self.cost, before_permit=True)
        record: Row = dict(executor=EXECUTOR, revision=1, steps=[row])
        configure(record, self.cap, new=True)
        reserve_estimate(record, row, "omni" if self.video else "3", self.cost)
        return record

    def reserve(self, observed: Any) -> None:
        if time.monotonic() >= self.quote_deadline:
            raise ValidationError("Quote expired. Review a new web quote.")
        if self.reserved or type(observed) is not int or observed != self.cost:
            raise ValidationError("Invalid or repeated generation authorization.")
        check_profile(self.store.profile, render=True)
        check_new_batch(self.store)
        record = self.initial_record()
        row = record["steps"][0]
        attempt = row["click_id"]
        _daily_budget.check(self.cost)
        # Shared with the SDK path. Refuse before anything is counted or recorded.
        _pacing.require_slot(self.gap)
        _daily_budget.reserve(self.cost)
        self.store.save(record, start=True)
        _atomic_write_json(_pending(self.store), [self.store.identity, attempt], durable=True)
        # Only the earlier, durable state proves a permit could not have left.
        del row["before_permit"]
        self.store.save(record)
        self.reserved = True
        check_profile(self.store.profile, render=True)

    def note_click(self, *, stopped: bool = False) -> None:
        if self.granted:
            record = self.store.load()
            if record and not record["steps"][0].get("click_reported"):
                row = record["steps"][0]
                if stopped:
                    row["stopped_before_click"] = True
                else:
                    row.pop("stopped_before_click", None)
                    row["click_reported"] = True
                self.store.save(record)

    def accept(self, reply: Row) -> None:
        media = reply.get("media")
        if not (self.inputs and self.granted and reply.get("clicked") is True
                and not reply.get("error") and _valid_id(media or "") and media not in self.inputs):
            return
        record = self.store.load()
        if not record:
            raise uncertain()
        row = record["steps"][0]
        if row.get("click_reported") and row["status"] == "uncertain":
            if self.tagged:
                row.update(status="running", phase="awaiting_result", media_ids=[media])
            else:
                row["candidate"] = media
            self.store.save(record)

    def status(self, replay: bool) -> Row:
        state = self.store.status()
        row = state["steps"][0]
        if (state.get("executor") != EXECUTOR or row.get("transport") != "extension"
                or row["fingerprint"] != self.fingerprint):
            raise ValidationError("The shot key already belongs to another request.")
        return dict(status=state["status"], phase=row["phase"], click_id=row["click_id"],
                    revision=state["revision"], click_reported=row.get("click_reported", False),
                    stopped_before_click=row.get("stopped_before_click", False),
                    reused=replay, charged="maybe", retriable=False, next_action="stop" if row["phase"] == "closed_by_operator" else "reconcile",
                    estimated_committed=state["budget"]["estimated_committed"])

    def run(self, exchange: Any) -> Row:
        store = self.store
        with exclusive(store.path), exclusive(store.path.parent / "web-profile"), capture_risk(store.profile):
            if store.load():
                return self.status(True)
            check_profile(store.profile, render=True)
            check_new_batch(store)
            try:
                reply = exchange()
                self.accept(reply)
            except RiskChallengedError as exc:
                if self.reserved:
                    exc.charged, exc.next_action = "maybe", "reconcile"
                raise
            except Exception:
                if self.reserved:
                    raise uncertain() from None
                raise
            if not self.reserved:
                return {"error": "not_submitted", "step": reply.get("stage")}
            return self.status(False)
