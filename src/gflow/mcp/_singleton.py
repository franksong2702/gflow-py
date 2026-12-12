"""Hold an OS lock on a stable sibling of the atomically replaced jobs file."""
from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager

from ..paths import get_home_dir


class ServerBusyError(RuntimeError):
    pass


def _lock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def server_lease() -> Iterator[None]:
    path = get_home_dir().resolve() / ".mcp-server.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            _lock(fd)
        except OSError as exc:
            raise ServerBusyError(
                "Cannot acquire the exclusive MCP lock for GFLOW_HOME. "
                "Only one gflow-mcp server can run per home. Connect to the existing "
                "server or stop it before restarting. Do not delete the lock file."
            ) from exc
        yield
    finally:
        # Closing the descriptor releases the lock, including on process death.
        # Unlinking it would allow a new inode to bypass a concurrent holder.
        os.close(fd)
