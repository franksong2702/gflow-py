"""Cross-process advisory lease for persistent ``browser_profile`` directories.

Combines an in-process registry (fast-failing same-process contention to prevent
deadlocks) with a POSIX ``fcntl.flock`` advisory lock on a sibling ``.browser_profile.lock``
file so at most one Chrome instance (CLI, MCP server, or login flow) uses a given
``browser_profile`` directory at a time.

Design notes:
- The kernel lock is authoritative; JSON metadata written to the lock file is diagnostic
  only (PID, purpose, acquired_at) to help users identify contention.
- ``release()`` unlocks and closes the file descriptor without unlinking the lock file,
  avoiding the classic unlink/recreate inode race across concurrent processes.
- Contention fails fast by default. Setting ``GFLOW_LEASE_WAIT_SECONDS`` to a positive
  number opts cross-process waiters into bounded polling until the current holder exits.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .exceptions import ProfileLockedError

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

LEASE_WAIT_ENV = "GFLOW_LEASE_WAIT_SECONDS"
_POLL_INTERVAL_SECONDS = 0.25

_REGISTRY_LOCK = threading.Lock()
_ACTIVE_IN_PROCESS: dict[Path, dict[str, Any]] = {}


_NO_FCNTL_WARNED = False


def _warn_no_fcntl_once() -> None:
    global _NO_FCNTL_WARNED
    if fcntl is None and not _NO_FCNTL_WARNED:
        _NO_FCNTL_WARNED = True
        logger.warning(
            "fcntl is unavailable on this platform; browser_profile leases are in-process only "
            "and will NOT prevent concurrent CLI/MCP processes from sharing a profile."
        )


def resolve_lease_wait_seconds(explicit: float | None = None) -> float:
    """Resolve the cross-process lease wait timeout (seconds). Defaults to 0 (fail-fast)."""
    if explicit is not None:
        return max(0.0, float(explicit))
    raw = (os.environ.get(LEASE_WAIT_ENV) or "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return 0.0


def lock_file_for_profile(profile_dir: Path) -> Path:
    """Return the canonical sibling lock file path for a ``browser_profile`` directory."""
    resolved = profile_dir.expanduser().resolve()
    return resolved.parent / f".{resolved.name}.lock"


def _read_holder_metadata(lock_path: Path) -> dict[str, Any]:
    try:
        raw = lock_path.read_text(encoding="utf-8").strip()
        if raw:
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _write_holder_metadata(fd: int, metadata: dict[str, Any]) -> None:
    try:
        payload = (json.dumps(metadata, ensure_ascii=False) + "\n").encode("utf-8")
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, payload)
    except OSError:
        pass


class ProfileLease:
    """Exclusive cross-process + in-process lease on a ``browser_profile`` directory."""

    def __init__(
        self,
        profile_dir: Path,
        *,
        purpose: str = "browser",
        wait_seconds: float | None = None,
    ) -> None:
        self._profile_dir = profile_dir.expanduser().resolve()
        self._lock_path = lock_file_for_profile(self._profile_dir)
        self._purpose = purpose
        self._wait_seconds = resolve_lease_wait_seconds(wait_seconds)
        self._fd: int | None = None
        self._held = False

    @property
    def profile_dir(self) -> Path:
        return self._profile_dir

    @property
    def lock_path(self) -> Path:
        return self._lock_path

    @property
    def held(self) -> bool:
        return self._held

    def _build_metadata(self) -> dict[str, Any]:
        return {
            "pid": os.getpid(),
            "purpose": self._purpose,
            "profile_dir": str(self._profile_dir),
            "acquired_at": datetime.now(timezone.utc).isoformat(),
        }

    def _try_acquire_once(self) -> tuple[bool, bool, dict[str, Any]]:
        """Attempt one non-blocking acquisition.

        Returns ``(acquired, same_process_conflict, holder_metadata)``.
        """
        meta = self._build_metadata()
        _warn_no_fcntl_once()
        with _REGISTRY_LOCK:
            existing = _ACTIVE_IN_PROCESS.get(self._profile_dir)
            if existing is not None:
                return False, True, dict(existing)

            self._lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self._lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            if fcntl is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    os.close(fd)
                    return False, False, _read_holder_metadata(self._lock_path)
                except OSError:
                    os.close(fd)
                    raise

            _write_holder_metadata(fd, meta)
            self._fd = fd
            self._held = True
            _ACTIVE_IN_PROCESS[self._profile_dir] = meta
            return True, False, meta

    def _raise_locked(self, holder: dict[str, Any], *, same_process: bool) -> None:
        holder_pid = holder.get("pid")
        holder_purpose = holder.get("purpose") or "unknown"
        who = (
            f"this process ({holder_purpose})"
            if same_process
            else (f"PID {holder_pid} ({holder_purpose})" if holder_pid else "another process")
        )
        subject = "Session file" if self._purpose.startswith("session-") else "Browser profile"
        raise ProfileLockedError(
            f"{subject} {self._profile_dir} is currently locked by {who}. "
            "Wait for the active command/MCP operation to finish or set "
            f"{LEASE_WAIT_ENV}=30 to wait automatically.",
            details={
                "profile_dir": str(self._profile_dir),
                "lock_path": str(self._lock_path),
                "same_process": same_process,
                "holder": holder,
            },
        )

    def acquire(self) -> "ProfileLease":
        if self._held:
            return self
        deadline = time.monotonic() + self._wait_seconds
        while True:
            ok, same_proc, holder = self._try_acquire_once()
            if ok:
                return self
            if same_proc or time.monotonic() >= deadline:
                self._raise_locked(holder, same_process=same_proc)
            time.sleep(min(_POLL_INTERVAL_SECONDS, max(0.01, deadline - time.monotonic())))

    async def aacquire(self) -> "ProfileLease":
        if self._held:
            return self
        deadline = time.monotonic() + self._wait_seconds
        while True:
            ok, same_proc, holder = self._try_acquire_once()
            if ok:
                return self
            if same_proc or time.monotonic() >= deadline:
                self._raise_locked(holder, same_process=same_proc)
            await asyncio.sleep(min(_POLL_INTERVAL_SECONDS, max(0.01, deadline - time.monotonic())))

    def release(self) -> None:
        if not self._held:
            return
        with _REGISTRY_LOCK:
            self._held = False
            _ACTIVE_IN_PROCESS.pop(self._profile_dir, None)
            fd = self._fd
            self._fd = None
        if fd is not None:
            # Clear diagnostic holder metadata while still holding the lock so stale PIDs
            # never masquerade as an active holder after release.
            try:
                os.ftruncate(fd, 0)
            except OSError:
                pass
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self) -> "ProfileLease":
        return self.acquire()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()

    async def __aenter__(self) -> "ProfileLease":
        return await self.aacquire()

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()
