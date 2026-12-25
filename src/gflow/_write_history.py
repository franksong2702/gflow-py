"""Derive local, profile-scoped context from retained events without session material."""
from __future__ import annotations

import sqlite3
from typing import Any

GUARDED = "request_browser_guarded"
_BASE = {GUARDED: None, "guarded_mcp_scheduled": True, "guarded_mcp_idle": False}
IMAGE_UPLOADS = {kind: kind + "_upload_image" for kind in _BASE}
UPLOAD = "extension_upload_sent"
CLICK_IMAGE = "extension_click_permitted_image"
CLICK_VIDEO = "extension_click_permitted_video"
EXTENSION_WRITES = {UPLOAD: "upload_image", CLICK_IMAGE: "generate_image", CLICK_VIDEO: "generate_video"}
SCHEDULED = {**_BASE, **{upload: _BASE[kind] for kind, upload in IMAGE_UPLOADS.items()},
             **dict.fromkeys(EXTENSION_WRITES)}
VIDEO_UPLOAD = "upload_video_started"


def upload_attempts(events: list[dict[str, Any]]) -> dict[str, int]:
    """Count dispatches across the full window before history normalizes event names."""
    return {
        "upload_image": sum(e["kind"] in (*IMAGE_UPLOADS.values(), UPLOAD) for e in events),
        "upload_video": sum(e["kind"] == VIDEO_UPLOAD for e in events),
    }


_OPERATIONS = {kind: {"operation": op} for kind, op in
               {**dict.fromkeys(IMAGE_UPLOADS.values(), "upload_image"), **EXTENSION_WRITES}.items()}
UPDATES = {"session_login": "login", "session_import": "import", "session_rotate": "httpx_rotate",
           "recovery_sibling": "sibling", "recovery_browser": "browser"}
RECOVERY = {"recovery_" + route: route for route in ("browser", "disk", "rotation", "sibling")}
WINDOW = 600


def history(db: sqlite3.Connection, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Newest 20 writes. Seed from retained events before the report window."""
    if not any(e["kind"] in SCHEDULED for e in events):
        return []
    last: dict[str, tuple[str, float]] = {}
    for group, kinds in (("update", UPDATES), ("recovery", RECOVERY),
                         ("write", SCHEDULED), ("verify", {"session_verified": True})):
        slots = ",".join("?" for _ in kinds)
        row = db.execute(
            f"SELECT kind,at FROM events WHERE at<? AND kind IN ({slots}) ORDER BY at DESC,rowid DESC LIMIT 1",
            (events[0]["at"], *kinds),
        ).fetchone()
        if row:
            last[group] = (row[0], row[1])
    result = []
    for e in events:
        kind, at = e["kind"], e["at"]
        if kind in SCHEDULED:
            result.append(_snapshot(last, kind, at) | _OPERATIONS.get(kind, {}))
            last["write"] = (kind, at)
            if kind not in EXTENSION_WRITES:
                e["kind"] = GUARDED  # Keep the public request counters stable.
        if kind in UPDATES:
            last["update"] = (kind, at)
        if kind in RECOVERY:
            last["recovery"] = (kind, at)
        if kind == "session_verified":
            last["verify"] = (kind, at)
    return result[-20:][::-1]


def _snapshot(last: dict[str, tuple[str, float]], kind: str, at: float) -> dict[str, Any]:
    def age(group: str) -> float | None:
        return round(at - last[group][1], 3) if group in last else None

    return {
        "at": at,
        "transport": "extension" if kind in EXTENSION_WRITES else "browser",
        "session_update": UPDATES[last["update"][0]] if "update" in last else None,
        "session_update_age_seconds": age("update"),
        "httpx_verify_age_seconds": age("verify"),
        "recovery_route": RECOVERY[last["recovery"][0]] if "recovery" in last else None,
        "recovery_age_seconds": age("recovery"),
        "recovery_within_600s": at - last["recovery"][1] <= WINDOW if "recovery" in last else None,
        "mcp_keepalive_scheduled": SCHEDULED[kind],
        "previous_write_age_seconds": age("write"),
    }
