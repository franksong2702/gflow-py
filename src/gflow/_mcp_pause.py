"""Operator-controlled account stops. No FastMCP dependency for the CLI."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ._stats import event
from .exceptions import ERR_INTERNAL, GFlowError, QuotaExceededError, RiskChallengedError
from .paths import get_active_profile, get_profile_dir

# Independent markers keep a concurrent quota signal from replacing a risk stop.
PAUSES = {"risk": RiskChallengedError, "quota": QuotaExceededError}
# Two local profiles can hold the same Google account, and gflow cannot tell offline.
# A risk stop therefore blocks every profile under this GFLOW_HOME. Quota stays per profile.
SHARED = frozenset({"risk"})
RISK_COOLDOWN_SECONDS = 24 * 3600.0


class PauseStore:
    def __init__(self, profile: str):
        self.directory = get_profile_dir(profile, create=False)

    def _path(self, reason: str) -> Path:
        if reason not in PAUSES:
            raise ValueError("Unknown MCP pause reason")
        return self.directory / f"mcp-{reason}.pause"

    def _held(self, reason: str) -> bool:
        try:
            self._path(reason).lstat()
        except (FileNotFoundError, NotADirectoryError):
            return False
        return True

    def owner(self, reason: str) -> str | None:
        """Profile holding the marker: this one first, then any sibling for shared reasons."""
        if self._held(reason):
            return self.directory.name
        if reason not in SHARED:
            return None
        try:
            names = sorted(os.listdir(self.directory.parent))
        except FileNotFoundError:
            return None
        for name in names:
            sibling = PauseStore.__new__(PauseStore)
            sibling.directory = self.directory.parent / name
            if sibling._held(reason):
                return name
        return None

    def active(self) -> str | None:
        return next((reason for reason in PAUSES if self.owner(reason)), None)

    def record(self, reason: str, code: int | None = None) -> None:
        # Presence alone is authoritative, even for stale or empty files.
        # The content is a note for the operator. A repeated signal restarts the cooldown.
        path = self._path(reason)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.touch(mode=0o600)
        note = {"recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "reason": reason, "public_error_code": code}
        try:
            path.write_text(json.dumps(note), encoding="utf-8")
        except OSError:
            pass

    def cooldown_remaining(self, reason: str) -> float:
        """Seconds before this profile's own risk marker may be cleared without an override."""
        if reason != "risk":
            return 0.0
        try:
            age = time.time() - self._path(reason).lstat().st_mtime
        except FileNotFoundError:
            return 0.0
        return min(RISK_COOLDOWN_SECONDS, max(0.0, RISK_COOLDOWN_SECONDS - age))

    def clear(self, reason: str) -> bool:
        try:
            self._path(reason).unlink()
        except FileNotFoundError:
            return False
        return True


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
        exc.details["pause_storage_error"] = True
        return
    event(profile, "paused_risk")
    risk_code_event(profile, exc)


def risk_code_event(profile: str | None, exc: GFlowError) -> None:
    code = exc.details.get("public_error_code")
    if type(code) is int and code in (49, 50, 76):
        event(profile, f"public_error_{code}")
