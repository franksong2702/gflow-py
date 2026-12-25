"""Per-profile local observations. No network, free text or raw media identifiers."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, suppress
from contextvars import ContextVar
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from ._write_history import history, upload_attempts
from .paths import get_home_dir, validate_profile_name

Row = dict[str, Any]
_SCHEMA = """
CREATE TABLE IF NOT EXISTS rpc_trace(
 at REAL, call_id TEXT, transport TEXT, operation TEXT, attempt INTEGER,
 phase TEXT, http_status INTEGER, error_code TEXT, public_code INTEGER);
CREATE INDEX IF NOT EXISTS rpc_trace_idx ON rpc_trace(at);
CREATE TABLE IF NOT EXISTS workflows(
 id TEXT PRIMARY KEY, started REAL, source TEXT, state TEXT, observed_start INTEGER,
 resolutions INTEGER, reused INTEGER, revision INTEGER);
CREATE INDEX IF NOT EXISTS workflow_start_idx ON workflows(started);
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
    "running": "Check current job state. Historical running entries may be stale. Do not resubmit.",
    "partial": "Review successful outputs before retrying a step.",
    "failed": "Inspect the failed step and retry only after resolving the cause.",
}


_muted: ContextVar[bool] = ContextVar("gflow_stats_muted", default=False)


@contextmanager
def muted(on: bool) -> Iterator[None]:
    """Honor a caller's GFLOW_STATS=0 in a process that has its own environment."""
    token = _muted.set(_muted.get() or on)
    try:
        yield
    finally:
        _muted.reset(token)


def enabled() -> bool:
    return not _muted.get() and os.getenv("GFLOW_STATS", "1").lower() not in {"0", "false", "off"}


Write = Callable[[sqlite3.Connection], None]


def _check_path(path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        if Path(str(path) + suffix).is_symlink():
            raise OSError("Unsafe stats path")


def _begin_write(db: sqlite3.Connection) -> None:
    # WAL discovery itself can return BUSY, even before switching modes.
    # Retry setup only. A callback or COMMIT must never be replayed.
    deadline = time.monotonic() + 2
    while True:
        try:
            _prepare(db)
            db.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as exc:
            db.rollback()
            code = getattr(exc, "sqlite_errorcode", 0)
            remaining = deadline - time.monotonic()
            if code & 0xff != sqlite3.SQLITE_BUSY or remaining <= 0:
                raise
            time.sleep(min(remaining, 0.01))
            # Bound SQLite's own wait on subsequent attempts to the remaining budget.
            ms = max(0, int((deadline - time.monotonic()) * 1000))
            db.execute(f"PRAGMA busy_timeout={ms}")


def _prepare(db: sqlite3.Connection) -> None:
    if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
        if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise sqlite3.OperationalError("WAL unavailable")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("PRAGMA foreign_keys=ON")
    if db.execute("PRAGMA user_version").fetchone()[0] < 3:
        db.executescript("BEGIN IMMEDIATE;" + _SCHEMA + "PRAGMA user_version=3; COMMIT;")


class _Writer:
    """One bounded FIFO per database. Never hold the queue lock during I/O."""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.queue: deque[tuple[Write, threading.Event]] = deque()
        self.failures: Counter[str] = Counter()
        self.next_purge = 0.0
        self.initialized = False

    def submit(self, write: Write, wait: float) -> None:
        done = threading.Event()
        with self.lock:
            if len(self.queue) >= 256:
                self.failures["queue_full"] += 1
                return
            self.queue.append((write, done))
            if len(self.queue) == 1:
                try:
                    threading.Thread(
                        target=self._drain, daemon=True, name="gflow-stats"
                    ).start()
                except Exception:
                    self.queue.pop()
                    self.failures["thread_start"] += 1
                    return
        # Normally durable before return. Don't wait for a busy database.
        done.wait(wait)

    def _drain(self) -> None:
        while True:
            with self.lock:
                write, done = self.queue[0]
            failure = None
            try:
                self._commit(write)
            except sqlite3.Error as exc:
                failure = getattr(exc, "sqlite_errorname", None) or "sqlite"
            except Exception:
                failure = "other"
            with self.lock:
                if failure:
                    self.failures[failure] += 1
                else:
                    self.initialized = True
                self.queue.popleft()
                done.set()
                if not self.queue:
                    return

    def _commit(self, write: Write) -> None:
        path = self.path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _check_path(path)
        with suppress(FileExistsError):
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        with closing(sqlite3.connect(path, timeout=2)) as db:
            _begin_write(db)
            purge = time.monotonic() >= self.next_purge
            with db:
                if purge:
                    cutoff = time.time() - 90 * 86400
                    db.execute("DELETE FROM attempts WHERE started < ?", (cutoff,))
                    db.execute("DELETE FROM workflows WHERE started < ?", (cutoff,))
                    db.execute("DELETE FROM rpc_trace WHERE at < ?", (time.time() - 7 * 86400,))
                    db.execute("DELETE FROM events WHERE at < ?", (cutoff,))
                write(db)
            if purge:
                self.next_purge = time.monotonic() + 3600

    def counts(self) -> tuple[int, int]:
        with self.lock:
            last = self.queue[-1][1] if self.queue else None
            # Only readers wait for the first local commit. A DB file may
            # already exist while the schema is still being created.
            wait = 0.05 if self.initialized else 1.0
        if last:
            last.wait(wait)
        with self.lock:
            return len(self.queue), sum(self.failures.values())


_writers: dict[tuple[int, Path], _Writer] = {}


def _writer(path: Path) -> _Writer:
    # Key by absolute path and PID so a fork never waits on its parent's queue.
    key = (os.getpid(), path)
    return _writers.get(key) or _writers.setdefault(key, _Writer(path))


def flush(timeout: float = 2.0) -> None:
    """Let this process's queued writes land before it exits. Bounded, and never raises."""
    with suppress(Exception):
        deadline = time.monotonic() + timeout
        for (pid, _), writer in list(_writers.items()):
            if pid != os.getpid():
                continue
            with writer.lock:
                last = writer.queue[-1][1] if writer.queue else None
            if last is not None:
                last.wait(max(0.0, deadline - time.monotonic()))


def _path(profile: str) -> Path:
    return (
        get_home_dir(create=False).absolute()
        / "profiles"
        / validate_profile_name(profile)
        / "stats.sqlite3"
    )


def _submit(profile: str, write: Write, wait: float = 0.04) -> None:
    with suppress(Exception):
        if enabled():
            path = _path(profile)
            _writer(path).submit(write, wait)


def event(profile: str | None, kind: str, balance: int | None = None, *, wait: float = 0.005) -> float:
    at = time.time()

    def insert(db: sqlite3.Connection) -> None:
        db.execute("INSERT INTO events VALUES(?,?,?)", (at, kind, balance))

    if profile:
        _submit(profile, insert, wait=wait)
    return at


def workflow(
    profile: str,
    key: str,
    source: str,
    state: str,
    *,
    start: bool = False,
    resolution: bool = False,
    reused: bool = False,
    revision: int = 1,
) -> None:
    """One latest observation per CLI invocation or hashed named plan, in its original cohort."""
    at = time.time()

    def insert(db: sqlite3.Connection) -> None:
        db.execute(
            """
            INSERT INTO workflows VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
              state=excluded.state,
              resolutions=resolutions + (excluded.revision > revision) * excluded.resolutions,
              reused=excluded.reused, revision=excluded.revision
            WHERE excluded.revision >= revision
        """,
            (key, at, source, state, start, resolution, reused, revision),
        )

    # A CLI process can exit immediately after its terminal observation.
    # Let that final queued write finish without blocking the submission path.
    terminal = source == "cli" and state in {"returned", "stopped"}
    _submit(profile, insert, wait=1.0 if terminal else 0.04)


def _workflows(rows: list[Row]) -> Row:
    cli = [r for r in rows if r["source"] == "cli"]
    plans = [r for r in rows if r["source"] == "mcp"]
    cohort = [r for r in plans if r["observed_start"]]
    done = [r for r in cohort if r["state"] == "completed"]
    clean = sum(r["revision"] == 1 for r in done)
    return {
        "cli": dict(
            executions=len(cli),
            outcomes=dict(Counter(r["state"] for r in cli)),
            runs_with_reuse=sum(r["reused"] for r in cli),
        ),
        "mcp": dict(
            observed=len(plans),
            started=len(cohort),
            missing_start=len(plans) - len(cohort),
            states=dict(Counter(r["state"] for r in plans)),
            explicit_resolutions=sum(r["resolutions"] for r in plans),
            completed=len(done),
            incomplete=len(cohort) - len(done),
            completion_rate=len(done) / len(cohort) if cohort else None,
            unassisted_proxy_rate=clean / len(cohort) if cohort else None,
        ),
        "note": "First observation cohort. CLI returns do not verify media. Named plan proxy excludes explicit resolution, edits and cancellation. External intervention and lost observations may be invisible.",
    }


def _outcome(states: list[str], count: int) -> str:
    if not states or "running" in states:
        return "running"
    if len(states) < count or len(set(states)) > 1:
        return "partial"
    return states[0]


def record(profile: str, row: Row, outputs: dict[str, str]) -> None:
    row, outputs = dict(row), dict(outputs)

    def insert(db: sqlite3.Connection) -> None:
        if outputs:
            row["outcome"] = _outcome(list(outputs.values()), row["count"])
        key = db.execute(
            """INSERT INTO attempts VALUES(NULL,:started,:source,:operation,
            :model,:count,:aspect,:resolution,:seconds,:refs,:estimate,:submitted,
            :outcome,:reason,:elapsed_ms)""",
            row,
        ).lastrowid
        if row.get("guarded_at") is not None:
            # Additive extension for existing v2 databases. Retention follows attempts.
            db.execute("""CREATE TABLE IF NOT EXISTS write_links(
                attempt INTEGER PRIMARY KEY REFERENCES attempts ON DELETE CASCADE,
                at REAL NOT NULL, checked INTEGER)""")
            db.execute("INSERT INTO write_links VALUES(?,?,?)",
                       (key, row["guarded_at"], row.get("quote_checked")))
        db.executemany(
            "INSERT INTO outputs VALUES(?,?,?)",
            [(h, key, state) for h, state in outputs.items()],
        )

    _submit(profile, insert)


def settle(profile: str, updates: dict[str, str], reason: str | None) -> None:
    """Only advance unresolved outputs, even across restarts and overlapping polls."""
    if not updates:
        return
    updates = dict(updates)
    observed = time.time()

    def update(db: sqlite3.Connection) -> None:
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
                (status, reason, max(0, int((observed - start) * 1000)), key),
            )

    _submit(profile, update)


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
    finished = sum(outcomes[s] for s in ("completed", "partial", "failed", "rejected"))
    observed = [r["elapsed_ms"] for r in rows if r["outcome"] == "completed"]
    return dict(
        attempts=len(rows),
        outcomes=dict(outcomes),
        reasons=dict(reasons),
        events=dict(signals),
        recent_events=[
            {"at": e["at"], "kind": e["kind"]} for e in events if e["kind"] != "balance"
        ][-20:],
        terminal_attempts=finished,
        completion_rate=outcomes["completed"] / finished if finished else None,
        by_source=dict(Counter(r["source"] for r in rows)),
        by_model=dict(Counter(r["model"] for r in rows)),
        by_operation=dict(Counter(r["operation"] for r in rows)),
        mean_completed_ms=round(sum(observed) / len(observed)) if observed else None,
        credits=_credits(rows, [e for e in events if e["kind"] == "balance"]),
        advice=[hint for k, hint in _HINTS.items() if k in diagnostics],
        recent=rows[:20],
    )


def _report_rows(result: Row, status: str, rows: list[Row], events: list[Row]) -> Row:
    result.setdefault("guarded_writes", [])
    result.setdefault("extension_events", [])
    summary = _summary(rows, events)
    result.setdefault("workflows", _workflows([]))
    if result["pending_writes"] or result["dropped_writes"]:
        summary["advice"].insert(
            0,
            "History may be incomplete. Check current job state before taking action.",
        )
    return dict(result, status=status, **summary)


def report(profile: str, period: str = "day", offset: int = 0, *, diagnostic: bool = False) -> Row:
    if diagnostic:
        from ._diagnostic import sanitize
        return sanitize(_read(profile, period, offset, True))
    return _read(profile, period, offset, False)


def _read(profile: str, period: str, offset: int, diagnostic: bool) -> Row:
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
        path = _path(profile)
        pending, dropped = _writer(path).counts()
        result.update(pending_writes=pending, dropped_writes=dropped)
        _check_path(path)
        if not path.exists():
            result["upload_attempts"] = upload_attempts([])
            return _report_rows(result, "empty", [], [])
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)
        try:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            fields = "at,kind" if diagnostic else "at,kind,balance"
            events = [
                dict(e)
                for e in db.execute(
                    f"SELECT {fields} FROM events WHERE at>=? AND at<? ORDER BY at,rowid",
                    bounds,
                )
            ]
            result["upload_attempts"] = upload_attempts(events)
            from ._extension_stats import recent
            extension = recent(db, events)
            writes = history(db, events)
            if diagnostic:
                from ._diagnostic import samples
                return dict(result, status="ok", samples=samples(db, writes), extension_events=extension)
            rows = [
                dict(r)
                for r in db.execute(
                    """SELECT started,source,operation,model,count,
                aspect,resolution,seconds,refs,estimate,submitted,outcome,reason,elapsed_ms
                FROM attempts WHERE started>=? AND started<? ORDER BY started DESC""",
                    bounds,
                )
            ]
            result.update(guarded_writes=writes, extension_events=extension)
            if db.execute("PRAGMA user_version").fetchone()[0] >= 2:
                result["workflows"] = _workflows([
                    dict(r) for r in db.execute(
                        """SELECT source,state,observed_start,resolutions,revision,reused
                        FROM workflows WHERE started>=? AND started<?""", bounds
                    )
                ])
            return _report_rows(result, "ok", rows, events)
        finally:
            db.close()
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return dict(
            result,
            status="unavailable",
            advice=["Check local stats database and permissions."],
        )
