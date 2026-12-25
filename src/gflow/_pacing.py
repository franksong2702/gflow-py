"""Spacing between guarded writes, shared by every local process under one GFLOW_HOME."""

from __future__ import annotations

import json
import math
import os
import random
import time
from collections.abc import Callable

from ._file_lock import locked
from .exceptions import ERR_INTERNAL, GFlowError, ValidationError
from .paths import _atomic_write_json, get_home_dir

MUTATION_INTERVAL_ENV = "GFLOW_MIN_MUTATION_INTERVAL"
DEFAULT_MIN_MUTATION_INTERVAL_SECONDS = 30.0
DEFAULT_MUTATION_JITTER_SECONDS = 5.0
MAX_SLOT_GAPS = 4  # give up on a contested write slot after this many gaps
MIN_SLOT_WAIT_SECONDS = 60.0
_BUSY_RETRY_SECONDS = 0.05


def resolve_interval(explicit: float | None = None) -> float:
    if explicit is not None:
        return max(0.0, float(explicit))
    raw = (os.environ.get(MUTATION_INTERVAL_ENV) or "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return DEFAULT_MIN_MUTATION_INTERVAL_SECONDS


def _max_jitter(interval: float) -> float:
    return min(DEFAULT_MUTATION_JITTER_SECONDS, interval * 0.25)


def jittered(interval: float) -> float:
    return interval + random.uniform(0.0, _max_jitter(interval))


def contention() -> GFlowError:
    return GFlowError(
        "Other local gflow processes keep taking the write slot. Nothing was submitted.",
        retriable=False, charged="no", next_action="wait", details={"cause": "PACING_CONTENTION"},
    )


def too_soon(seconds: int) -> ValidationError:
    return ValidationError(
        f"Another guarded write was sent moments ago. Nothing was submitted. Wait {seconds} s, then try again.",
        next_action="wait", details={"cause": "PACING", "wait_seconds": seconds},
    )


def _claim(gap: float, clock: Callable[[], float], take: bool) -> float:
    home = get_home_dir()
    state = home / "last-guarded-write.json"
    try:
        with locked(home / ".last-guarded-write.lock"):
            now = clock()
            try:
                last = json.loads(state.read_text(encoding="utf-8"))["at"]
                known = type(last) in (int, float) and math.isfinite(last) and last <= now
            except FileNotFoundError:
                if take:
                    _atomic_write_json(state, {"at": now})  # first write on this machine
                return 0.0
            except (ValueError, KeyError, TypeError, OverflowError):
                last, known = now, False
            if not known:
                # Damaged state or a clock moved back: count it as a write that just happened.
                _atomic_write_json(state, {"at": now})
                return gap
            if now - last < gap:
                # Rounding can leave a remainder near zero, which would spin.
                return max(_BUSY_RETRY_SECONDS, gap - (now - last))
            if take:
                _atomic_write_json(state, {"at": now})
            return 0.0
    except BlockingIOError:
        return _BUSY_RETRY_SECONDS


def claim(gap: float, *, take: bool = True, clock: Callable[[], float] = time.time) -> float:
    """Take the write slot now and return 0, or return the seconds to wait before asking again.

    Call this immediately before dispatch. The check and the claim share one lock, so two
    processes cannot both take a slot, and a slow browser start cannot make a claim stale.
    With ``take=False`` only the wait is reported. A browser that stalls after the claim can
    still send late: the lock is not held across the request, so a hang cannot block others.
    """
    try:
        return _claim(gap, clock, take)
    except OSError as exc:
        raise GFlowError(
            "Cannot save write spacing. Nothing was submitted. Check GFLOW_HOME permissions.",
            error_code=ERR_INTERNAL, retriable=False, charged="no", next_action="none",
            details={"cause": "PACING_STATE_UNAVAILABLE"},
        ) from exc


def require_slot(gap: float, *, take: bool = True) -> None:
    """Refuse instead of waiting, for callers that hold a page. A gap of 0 turns spacing off."""
    if gap <= 0:
        return
    wait = 0.0
    for _ in range(5):
        if (wait := claim(gap, take=take)) <= 0:
            return
        if wait > _BUSY_RETRY_SECONDS:
            break
        time.sleep(wait)  # another process is only reading or writing the slot file
    raise too_soon(math.ceil(wait))


def wait_for_slot(check: Callable[[], None], *, take: bool = True) -> None:
    """Wait for the slot before contacting the extension. ``check`` runs again after every wait.

    With ``take=False`` the slot is left for the host, which takes it with the click permit.
    """
    interval = resolve_interval()
    if interval <= 0:
        return
    # The host draws its own jitter, so leave room for the longest one.
    gap = jittered(interval) if take else interval + _max_jitter(interval)
    deadline = time.monotonic() + max(MIN_SLOT_WAIT_SECONDS, MAX_SLOT_GAPS * gap)
    while (wait := claim(gap, take=take)) > 0:
        if time.monotonic() >= deadline:
            raise contention()
        time.sleep(wait)
        check()
