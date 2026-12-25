"""Local-only, allowlisted view. Never serialize raw database rows or normal reports."""
from __future__ import annotations

import sqlite3
from typing import Any

Row = dict[str, Any]
_ENUMS = {
    "source": {"cli", "mcp", "sdk"},
    "operation": {"generate_image", "generate_video", "extend_video", "edit_video",
                  "upsample_image", "upsample_video", "decompose_image_layers"},
    "outcome": {"running", "partial", "completed", "failed", "uncertain", "rejected"},
    "reason": {"risk", "auth", "budget", "quota", "rate_limit", "profile_busy",
               "validation", "cancelled", "timeout", "upstream"},
}
_CONTEXT = (
    "transport", "session_update", "session_update_age_seconds", "httpx_verify_age_seconds",
    "recovery_route", "recovery_age_seconds", "recovery_within_600s",
    "mcp_keepalive_scheduled", "previous_write_age_seconds",
)


def sanitize(result: Row) -> Row:
    # Includes disabled, empty and unavailable paths. No dates or free-form advice.
    return {k: result[k] for k in ("period", "status", "pending_writes", "dropped_writes", "upload_attempts")
            if k in result} | {
        "guarded_writes": result.get("samples", []),
        "extension_events": [{k: e[k] for k in ("event", "previous_write_age_seconds")}
                             for e in result.get("extension_events", [])],
    }


def _links(db: sqlite3.Connection, writes: list[Row]) -> dict[float, Row]:
    if not writes or not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='write_links'"
    ).fetchone():
        return {}
    # Never guess by proximity. Discard collisions even beyond the newest 20.
    slots = ",".join("?" for _ in writes)
    return {r["at"]: dict(r) for r in db.execute(
        f"""SELECT w.at,w.checked,a.source,a.operation,a.outcome,a.reason,a.elapsed_ms
        FROM write_links w JOIN attempts a ON a.id=w.attempt
        WHERE w.at IN ({slots}) GROUP BY w.at HAVING count(*)=1
        AND (SELECT count(*) FROM events e WHERE e.at=w.at)=1""",
        tuple(w["at"] for w in writes),
    )}


def samples(db: sqlite3.Connection, writes: list[Row]) -> list[Row]:
    links = _links(db, writes)
    result = []
    for write in writes:
        known = write.get("operation")  # uploads and extension clicks carry their own
        attempt = {} if known else links.get(write["at"], {})
        sample = {k: write[k] for k in _CONTEXT}
        for key, values in _ENUMS.items():
            value = attempt.get(key)
            sample[key] = value if value in values else None
        if known:
            sample["operation"] = known
        elapsed = attempt.get("elapsed_ms")
        sample["attempt_elapsed_ms"] = elapsed if isinstance(elapsed, int) and elapsed >= 0 else None
        checked = attempt.get("checked")
        sample["expected_quote_checked"] = bool(checked) if checked in (0, 1) else None
        result.append(sample)
    return result
