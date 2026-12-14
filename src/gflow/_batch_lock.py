"""Stable per-plan lock shared by CLI and MCP, independent of the job store."""
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ._file_lock import lock_exclusive
from .exceptions import GFlowError


@contextmanager
def exclusive(path: Path | None) -> Iterator[None]:
    if path is None:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name("." + path.name + ".lock")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            lock_exclusive(fd)
        except OSError as exc:
            raise GFlowError("Batch is advancing. Batch checkpoint busy. Wait for the current operation to finish.",
                             retriable=False, charged="no", next_action="wait") from exc
        yield
    finally:
        os.close(fd)
