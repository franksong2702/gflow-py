"""Operator-controlled account stops. No FastMCP dependency for the CLI."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ._file_lock import locked
from ._stats import event
from .exceptions import ERR_INTERNAL, GFlowError, QuotaExceededError, RiskChallengedError
from .paths import _PROFILE_RE, _atomic_write_json, get_active_profile, get_home_dir, get_profile_dir

# Independent markers keep a concurrent quota signal from replacing a risk stop.
PAUSES = {"risk": RiskChallengedError, "quota": QuotaExceededError}
# Two local profiles can hold the same Google account, and gflow cannot tell offline.
# A risk stop therefore blocks every profile under this GFLOW_HOME. Quota stays per profile.
SHARED = frozenset({"risk"})
RISK_COOLDOWN_SECONDS = 24 * 3600.0
# Homes where neither the profile nor the shared marker could be saved. This process must still stop.
_UNSAVED_RISK: set[Path] = set()


def _exists(path: Path) -> bool:
    """Absence must be certain. Any other error propagates and counts as unreadable state."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


class PauseStore:
    def __init__(self, profile: str):
        self.directory = get_profile_dir(profile, create=False)

    def _path(self, reason: str) -> Path:
        if reason not in PAUSES:
            raise ValueError("Unknown MCP pause reason")
        return self.directory / f"mcp-{reason}.pause"

    def _fallback(self) -> Path:
        """Used when the profile directory refuses the marker, so other processes still stop."""
        return self.directory.parent.parent / "mcp-risk.pause"

    def _held(self, reason: str) -> bool:
        return _exists(self._path(reason))

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        """Recording a signal and clearing an old one must not interleave."""
        self.directory.parent.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with locked(self.directory.parent.parent / ".pause.lock", wait=0.5):
            yield

    def owner(self, reason: str) -> str | None:
        """Profile holding the marker: this one first, then any sibling for shared reasons."""
        shared = reason in SHARED
        if self._held(reason) or (shared and (self.directory.parent in _UNSAVED_RISK or _exists(self._fallback()))):
            return self.directory.name
        if not shared:
            return None
        try:
            names = sorted(os.listdir(self.directory.parent))
        except FileNotFoundError:
            return None
        for name in names:
            path = self.directory.parent / name
            # Not a profile, such as .DS_Store. A marker there could never be cleared by name.
            if not _PROFILE_RE.match(name) or not path.is_dir():
                continue
            sibling = PauseStore.__new__(PauseStore)
            sibling.directory = path
            if sibling._held(reason):
                return name
        return None

    def active(self) -> str | None:
        return next((reason for reason in PAUSES if self.owner(reason)), None)

    def record(self, reason: str, code: int | None = None) -> None:
        # Presence alone is authoritative, even for stale or empty files.
        # The content is a note for the operator. A repeated signal restarts the cooldown.
        # Replacing the file also replaces a symlink instead of writing through it.
        note = {"recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "reason": reason, "public_error_code": code}
        try:
            with self._exclusive():
                self._save(reason, note)
        except BlockingIOError:
            # Saving the stop matters more than the lock. The replacement itself is atomic.
            self._save(reason, note)

    def _save(self, reason: str, note: dict) -> None:
        try:
            _atomic_write_json(self._path(reason), note)
        except OSError:
            if reason not in SHARED:
                raise
            _atomic_write_json(self._fallback(), note)

    def cooldown_remaining(self, reason: str) -> float:
        """Seconds before this profile's own risk marker may be cleared without an override."""
        if reason != "risk":
            return 0.0
        ages = [time.time() - p.lstat().st_mtime for p in (self._path(reason), self._fallback()) if _exists(p)]
        if not ages:
            return 0.0
        age = min(ages)
        return min(RISK_COOLDOWN_SECONDS, max(0.0, RISK_COOLDOWN_SECONDS - age))

    def clear(self, reason: str) -> bool:
        with self._exclusive():
            return self._clear(reason)

    def clear_if_cooled(self, reason: str) -> tuple[bool, float]:
        """Clear unless the marker is recent, checking and deleting under one lock."""
        with self._exclusive():
            wait = self.cooldown_remaining(reason)
            return (False, wait) if wait > 0 else (self._clear(reason), 0.0)

    def _clear(self, reason: str) -> bool:
        if reason in SHARED:
            _UNSAVED_RISK.discard(self.directory.parent)
        held = [p for p in (self._path(reason), *([self._fallback()] if reason in SHARED else [])) if _exists(p)]
        for path in held:
            path.unlink(missing_ok=True)
        return bool(held)


PAUSE_STATE_UNREADABLE = "PAUSE_STATE_UNREADABLE"


def pause_state(store: PauseStore | None, memory_stop: str | None = None) -> tuple[str | None, bool]:
    """Report storage failures separately from confirmed account signals."""
    try:
        stored = store.active() if store else None
    except OSError:
        return PAUSE_STATE_UNREADABLE, True
    reason = next((r for r in PAUSES if r in (stored, memory_stop)), None)
    return PAUSES[reason].error_code if reason else None, bool(store and memory_stop)


def check_pause(reason: str | None, *, render: bool, details: dict, profile: str | None) -> None:
    if reason == PAUSE_STATE_UNREADABLE:
        raise GFlowError(
            "Cannot read pause state. Check GFLOW_HOME and profile directory permissions.",
            error_code=ERR_INTERNAL, retriable=False, charged="no", next_action="none",
            details={**details, "cause": PAUSE_STATE_UNREADABLE, "pause_storage_error": True},
        )
    for name, error in PAUSES.items():
        if reason == error.error_code and (render or name == "risk"):
            # Clear the marker where it lives. It can belong to another local profile.
            holder = (PauseStore(profile).owner(name) or profile) if profile else None
            command = f"gflow -p {holder} mcp resume --reason {name} --confirm" if holder else (
                f"gflow mcp resume --reason {name} --confirm"
            )
            raise error(
                f"Paused. After resolving the account issue, the operator can run {command}.",
                details={**details, "paused_reason": reason, "resume_command": command},
            )


def check_profile(profile: str, *, render: bool = False) -> None:
    """Use the same fail-closed check from CLI, SDK and background tasks."""
    try:
        reason, _ = pause_state(PauseStore(profile))
    except OSError:
        reason = PAUSE_STATE_UNREADABLE
    check_pause(reason, render=render, details={}, profile=profile)


@contextmanager
def risk_scope(profile: str) -> Iterator[None]:
    """Guard an independent profile, including bootstrap and reads."""
    check_profile(profile)
    with capture_risk(profile):
        yield


@contextmanager
def capture_risk(profile: str | None) -> Iterator[None]:
    """Save the first upstream risk result before a caller can catch or transform it."""
    try:
        yield
    except RiskChallengedError as exc:
        if profile:
            persist_risk(profile, exc)
        raise


def persist_risk(profile: str | None, exc: GFlowError) -> None:
    """Persist the upstream stop independently of opt-in/out telemetry."""
    if exc.error_code != RiskChallengedError.error_code or exc.details.get("paused_reason"):
        return
    try:
        profile = get_active_profile(profile)
        if getattr(exc, "_risk_saved_for", None) == profile:
            return
        code = exc.details.get("public_error_code")
        PauseStore(profile).record("risk", code if type(code) is int else None)
        setattr(exc, "_risk_saved_for", profile)
    except (OSError, GFlowError):
        _UNSAVED_RISK.add(get_home_dir(create=False) / "profiles")
        exc.details["pause_storage_error"] = True
        return
    event(profile, "paused_risk")
    risk_code_event(profile, exc)


def risk_code_event(profile: str | None, exc: GFlowError) -> None:
    code = exc.details.get("public_error_code")
    if type(code) is int and code in (49, 50, 76):
        event(profile, f"public_error_{code}")
