"""Local observations of the Chrome extension path. Fixed categories only, never page text."""
from __future__ import annotations

import sqlite3
from typing import Any

from . import _stats
from ._write_history import EXTENSION_WRITES, SCHEDULED

Row = dict[str, Any]
QUOTE = "extension_quote_requested"
REPORTED = "extension_click_reported"
STOPPED = "extension_stopped_before_click"
UNCERTAIN = "extension_click_uncertain"
ORIGINAL = "extension_original_requested"
RISK = "extension_risk_"
# The page names its step. The other two reports arrive outside a running step.
RISK_WORKER, RISK_HOST, RISK_UNKNOWN = RISK + "worker", RISK + "host", RISK + "page_unknown"
STAGES = ("project", "prompt", "approval", "ready", "watch", "quote_id", "parameters", "agent", "draft", "attachments", "settings", "duration", "tile", "picker", "preview", "selection", "price", "cleanup",
          "upload_file", "upload_zone", "upload_drop", "upload_wait")
KINDS = frozenset((QUOTE, *EXTENSION_WRITES, REPORTED, STOPPED, UNCERTAIN, ORIGINAL, RISK_WORKER, RISK_HOST, RISK_UNKNOWN,
                   *(RISK + "page_" + s for s in STAGES)))


def page_risk(profile: str, stage: Any) -> None:
    known = isinstance(stage, str) and stage in STAGES
    _stats.event(profile, RISK + "page_" + stage if known else RISK_UNKNOWN)


def recent(db: sqlite3.Connection, events: list[Row]) -> list[Row]:
    """Newest 20 extension events with the time since the previous guarded write on either path."""
    if not any(e["kind"] in KINDS for e in events):
        return []
    slots = ",".join("?" for _ in SCHEDULED)
    row = db.execute(f"SELECT max(at) FROM events WHERE at<? AND kind IN ({slots})",
                     (events[0]["at"], *SCHEDULED)).fetchone()
    last, result = row[0], []
    for e in events:
        if e["kind"] in KINDS:
            result.append(dict(at=e["at"], event=e["kind"], previous_write_age_seconds=None
                               if last is None else round(e["at"] - last, 3)))
        if e["kind"] in SCHEDULED:
            last = e["at"]
    return result[-20:][::-1]
