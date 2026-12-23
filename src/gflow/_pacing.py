"""Spacing between guarded writes, shared by every local process under one GFLOW_HOME."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable

from ._filelock import locked
from .exceptions import ERR_INTERNAL, GFlowError
from .paths import _atomic_write_json, get_home_dir

_BUSY_RETRY_SECONDS = 0.05


def _claim(gap: float, clock: Callable[[], float]) -> float:
    home = get_home_dir()
    state = home / "last-guarded-write.json"
    try:
        with locked(home / ".last-guarded-write.lock"):
            now = clock()
            try:
                last = json.loads(state.read_text(encoding="utf-8"))["at"]
                known = type(last) in (int, float) and math.isfinite(last) and last <= now
            except FileNotFoundError:
                _atomic_write_json(state, {"at": now})  # first write on this machine
                return 0.0
            except (ValueError, KeyError, TypeError):
                last, known = now, False
            if not known:
                # Damaged state or a clock moved back: count it as a write that just happened.
                _atomic_write_json(state, {"at": now})
                return gap
            if now - last < gap:
                # Rounding can leave a remainder near zero, which would spin.
                return max(_BUSY_RETRY_SECONDS, gap - (now - last))
            _atomic_write_json(state, {"at": now})
            return 0.0
    except BlockingIOError:
        return _BUSY_RETRY_SECONDS


def claim(gap: float, *, clock: Callable[[], float] = time.time) -> float:
    """Take the write slot now and return 0, or return the seconds to wait before asking again.

    Call this immediately before dispatch. The check and the claim share one lock, so two
    processes cannot both take a slot, and a slow browser start cannot make a claim stale.
    """
    try:
        return _claim(gap, clock)
    except OSError as exc:
        raise GFlowError(
            "Cannot save write spacing. Nothing was submitted. Check GFLOW_HOME permissions.",
            error_code=ERR_INTERNAL, retriable=False, charged="no", next_action="none",
            details={"cause": "PACING_STATE_UNAVAILABLE"},
        ) from exc
