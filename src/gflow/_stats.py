"""Per-profile local observations. No network, free text or raw media identifiers."""

from __future__ import annotations

import os
import sqlite3
import time
from collections import Counter
from contextlib import contextmanager, suppress
from datetime import date, datetime, timedelta
from typing import Any, Iterator

from .paths import get_profile_dir

Row = dict[str, Any]
_SCHEMA = """
CREATE TABLE IF NOT EXISTS attempts(
 id INTEGER PRIMARY KEY, started REAL, source TEXT, operation TEXT, model TEXT,
 count INTEGER, aspect TEXT, resolution TEXT, seconds INTEGER, refs INTEGER,
 estimate INTEGER, submitted REAL, outcome TEXT, reason TEXT, elapsed_ms INTEGER);
CREATE INDEX IF NOT EXISTS started_idx ON attempts(started);
CREATE TABLE IF NOT EXISTS outputs(
 hash TEXT, attempt INTEGER REFERENCES attempts ON DELETE CASCADE, state TEXT,
 PRIMARY KEY(hash,attempt));
CREATE INDEX IF NOT EXISTS attempt_idx ON outputs(attempt);
CREATE TABLE IF NOT EXISTS events(at REAL, kind TEXT, balance INTEGER);
CREATE INDEX IF NOT EXISTS event_idx ON events(at);
"""
_HINTS = {
    "risk": "Stop automated requests. Review the account manually before resuming.",
    "quota": "Check quota and balance before planning more work.",
    "rate_limit": "Respect Retry-After and reduce concurrency.",
    "auth": "Restore the session before any new submission.",
    "budget": "Reduce the request or review the budget and quote.",
    "validation": "Run offline preflight and correct the request.",
    "uncertain": "Reconcile existing results before retrying. Do not resubmit blindly.",
    "running": "Poll existing jobs. Do not start them again.",
    "partial": "Review successful outputs before retrying a step.",
    "failed": "Inspect the failed step and retry only after resolving the cause.",
}


def enabled() -> bool:
    return os.getenv("GFLOW_STATS", "1").lower() not in {"0", "false", "off"}


@contextmanager
def _writer(profile: str) -> Iterator[sqlite3.Connection]:
    path = get_profile_dir(profile) / "stats.sqlite3"
    if path.is_symlink():
        raise OSError("Unsafe stats path")
    with suppress(FileExistsError):
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    db = sqlite3.connect(path, timeout=0.05)
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(_SCHEMA)
        with db:
            cutoff = time.time() - 90 * 86400
            db.execute("DELETE FROM attempts WHERE started < ?", (cutoff,))
            db.execute("DELETE FROM events WHERE at < ?", (cutoff,))
            yield db
    finally:
        db.close()


def event(profile: str | None, kind: str, balance: int | None = None) -> None:
    with suppress(Exception):
        if enabled() and profile:
            with _writer(profile) as db:
                db.execute(
                    "INSERT INTO events VALUES(?,?,?)", (time.time(), kind, balance)
                )


def _outcome(states: list[str], count: int) -> str:
    if not states or "running" in states:
        return "running"
    if len(states) < count or len(set(states)) > 1:
        return "partial"
    return states[0]


def record(profile: str, row: Row, outputs: dict[str, str]) -> None:
    with _writer(profile) as db:
        if outputs:
            row["outcome"] = _outcome(list(outputs.values()), row["count"])
        key = db.execute(
            """INSERT INTO attempts VALUES(NULL,:started,:source,:operation,
            :model,:count,:aspect,:resolution,:seconds,:refs,:estimate,:submitted,
            :outcome,:reason,:elapsed_ms)""",
            row,
        ).lastrowid
        db.executemany(
            "INSERT INTO outputs VALUES(?,?,?)",
            [(h, key, state) for h, state in outputs.items()],
        )


def settle(profile: str, updates: dict[str, str], reason: str | None) -> None:
    """Only advance unresolved outputs, even across restarts and overlapping polls."""
    if not updates:
        return
    with _writer(profile) as db:
        keys = set()
        for h, state in updates.items():
            keys.update(
                r[0]
                for r in db.execute(
                    "SELECT attempt FROM outputs WHERE hash=? AND state='running'", (h,)
                )
            )
            db.execute(
                "UPDATE outputs SET state=? WHERE hash=? AND state='running'",
                (state, h),
            )
        for key in keys:
            count, start = db.execute(
                "SELECT count,started FROM attempts WHERE id=?", (key,)
            ).fetchone()
            states = [
                r[0]
                for r in db.execute("SELECT state FROM outputs WHERE attempt=?", (key,))
            ]
            status = _outcome(states, count)
            db.execute(
                """UPDATE attempts SET outcome=?,reason=coalesce(?,reason),
                elapsed_ms=? WHERE id=?""",
                (status, reason, max(0, int((time.time() - start) * 1000)), key),
            )


def _credits(rows: list[Row], points: list[Row]) -> Row:
    submitted = [
        r for r in rows if r["submitted"] is not None and r["outcome"] != "rejected"
    ]
    result: Row = {
        "estimated_known": sum(r["estimate"] or 0 for r in submitted),
        "unknown_estimates": sum(r["estimate"] is None for r in submitted),
        "balance_samples": len(points),
        "observed_net_decrease": None,
        "estimated_in_interval": None,
        "difference": None,
        "note": "Balance movement may include other activity or top-ups. Not per-job billing.",
    }
    if len(points) >= 2:
        a, b = points[0], points[-1]
        result.update(interval_start=a["at"], interval_end=b["at"])
        net = a["balance"] - b["balance"]
        result["observed_net_decrease"] = net
        prices = [
            r["estimate"] for r in submitted if a["at"] < r["submitted"] <= b["at"]
        ]
        if None not in prices:
            total = sum(prices)
            result.update(estimated_in_interval=total, difference=net - total)
    return result


def _summary(rows: list[Row], events: list[Row]) -> Row:
    reasons = Counter(r["reason"] for r in rows if r["reason"])
    outcomes = Counter(r["outcome"] for r in rows)
    signals = Counter(e["kind"] for e in events if e["kind"] != "balance")
    diagnostics = set(signals) | set(reasons) | set(outcomes)
    for signal, key in (
        ("paused_risk", "risk"),
        ("paused_quota", "quota"),
        ("cooldown", "rate_limit"),
    ):
        if signal in signals:
            diagnostics.add(key)
    finished = sum(outcomes[s] for s in ("completed", "partial", "failed"))
    observed = [r["elapsed_ms"] for r in rows if r["outcome"] == "completed"]
    return dict(
        attempts=len(rows),
        outcomes=dict(outcomes),
        reasons=dict(reasons),
        events=dict(signals),
        recent_events=[
            {"at": e["at"], "kind": e["kind"]} for e in events if e["kind"] != "balance"
        ][-20:],
        completion_rate=outcomes["completed"] / finished if finished else None,
        by_source=dict(Counter(r["source"] for r in rows)),
        by_model=dict(Counter(r["model"] for r in rows)),
        by_operation=dict(Counter(r["operation"] for r in rows)),
        mean_completed_ms=round(sum(observed) / len(observed)) if observed else None,
        credits=_credits(rows, [e for e in events if e["kind"] == "balance"]),
        advice=[hint for k, hint in _HINTS.items() if k in diagnostics],
        recent=rows[:20],
    )


def report(profile: str, period: str = "day", offset: int = 0) -> Row:
    """Use local calendar boundaries including across daylight saving transitions."""
    if period not in {"day", "week"} or not 0 <= offset <= 11:
        raise ValueError("Expected day or week and offset 0..11")
    today = date.today()
    width = timedelta(days=7 if period == "week" else 1)
    first = (
        today
        - timedelta(days=today.weekday() if period == "week" else 0)
        - width * offset
    )
    last = first + width
    bounds = tuple(
        datetime.combine(d, datetime.min.time()).timestamp() for d in (first, last)
    )
    result: Row = dict(
        period=period, start=str(first), end_exclusive=str(last), local_time=True
    )
    if not enabled():
        return dict(result, status="disabled")
    try:
        path = get_profile_dir(profile, create=False) / "stats.sqlite3"
        if path.is_symlink():
            raise OSError("Unsafe stats path")
        if not path.exists():
            return dict(result, status="empty", **_summary([], []))
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)
        try:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            rows = [
                dict(r)
                for r in db.execute(
                    """SELECT started,source,operation,model,count,
                aspect,resolution,seconds,refs,estimate,submitted,outcome,reason,elapsed_ms
                FROM attempts WHERE started>=? AND started<? ORDER BY started DESC""",
                    bounds,
                )
            ]
            events = [
                dict(e)
                for e in db.execute(
                    "SELECT at,kind,balance FROM events WHERE at>=? AND at<? ORDER BY at,rowid",
                    bounds,
                )
            ]
            return dict(result, status="ok", **_summary(rows, events))
        finally:
            db.close()
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return dict(
            result,
            status="unavailable",
            advice=["Check local stats database and permissions."],
        )
