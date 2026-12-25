"""Stable per-plan lock shared by CLI and MCP, independent of the job store."""
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ._file_lock import lock_exclusive
from .exceptions import GFlowError


BUSY = "LOCAL_BUSY"
BATCH_BUSY = "Batch is advancing. Batch checkpoint busy. Wait for the current operation to finish."
_RETRY_SECONDS = 0.1


@contextmanager
def exclusive(path: Path | None, *, message: str = BATCH_BUSY, wait: float = 0.0) -> Iterator[None]:
    """Hold the lock of ``path``. When it is busy, raise ``message`` after ``wait`` seconds.

    Wait only for steps that are free and read only. Anything that can spend must fail at once.
    """
    if path is None:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name("." + path.name + ".lock")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                lock_exclusive(fd)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise GFlowError(message, retriable=False, charged="no", next_action="wait",
                                     details={"cause": BUSY}) from exc
            time.sleep(_RETRY_SECONDS)
        yield
    finally:
        os.close(fd)
