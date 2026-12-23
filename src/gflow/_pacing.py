"""Spacing between guarded writes, shared by every local process under one GFLOW_HOME."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

from .paths import get_home_dir


def _path() -> Path:
    return get_home_dir() / "last-guarded-write"


@contextmanager
def _slot() -> Iterator[int]:
    fd = os.open(_path(), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)  # also releases the lock


def _read(fd: int) -> float | None:
    raw = os.pread(fd, 64, 0) if hasattr(os, "pread") else os.read(fd, 64)
    try:
        return float(raw) if raw else None
    except ValueError:
        return time.time()  # unreadable history counts as a write that just happened


def _write(fd: int, stamp: float) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    os.ftruncate(fd, 0)
    os.write(fd, repr(stamp).encode())


def claim(gap: float, *, clock: Callable[[], float] = time.time) -> float:
    """Take the next write slot and return 0, or return the seconds still to wait.

    The check and the claim share one lock, so two processes cannot both take a slot.
    A stamp from the future (clock moved back) waits at most one full gap.
    """
    with _slot() as fd:
        now, last = clock(), _read(fd)
        if last is not None and now - last < gap:
            if last > now:
                _write(fd, now)
                return gap
            return gap - (now - last)
        _write(fd, now)
        return 0.0


def mark(*, clock: Callable[[], float] = time.time) -> None:
    """Move the slot to the actual submission, which can trail the claim by a browser launch."""
    with _slot() as fd:
        _write(fd, clock())
