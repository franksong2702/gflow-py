"""Operator-controlled account stops. No FastMCP dependency for the CLI."""

from __future__ import annotations

from pathlib import Path

from .exceptions import QuotaExceededError, RiskChallengedError
from .paths import get_profile_dir

# Independent markers keep a concurrent quota signal from replacing a risk stop.
PAUSES = {"risk": RiskChallengedError, "quota": QuotaExceededError}


class PauseStore:
    def __init__(self, profile: str):
        self.directory = get_profile_dir(profile, create=False)

    def _path(self, reason: str) -> Path:
        if reason not in PAUSES:
            raise ValueError("Unknown MCP pause reason")
        return self.directory / f"mcp-{reason}.pause"

    def active(self) -> str | None:
        for reason in PAUSES:
            try:
                self._path(reason).lstat()
            except FileNotFoundError:
                continue
            return reason
        return None

    def record(self, reason: str) -> None:
        # Presence alone is authoritative, even for stale or empty files.
        path = self._path(reason)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            path.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            pass

    def clear(self, reason: str) -> bool:
        try:
            self._path(reason).unlink()
        except FileNotFoundError:
            return False
        return True
