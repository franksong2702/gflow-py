"""Exclusive OS locks between local processes."""

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


def lock_exclusive(fd: int) -> None:
    """Lock an open descriptor without waiting."""
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def locked(path: Path, *, wait: float = 0.0) -> Iterator[None]:
    """Hold ``path`` exclusively, or raise BlockingIOError once ``wait`` seconds have passed.

    Never hold it across an await. Closing the descriptor releases the lock.
    """
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                lock_exclusive(fd)
                break
            except (BlockingIOError, PermissionError) as exc:  # Windows reports contention as PermissionError
                if time.monotonic() >= deadline:
                    raise BlockingIOError("Local lock is busy.") from exc
                time.sleep(0.01)
        yield
    finally:
        os.close(fd)
