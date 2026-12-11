"""Detect when the `gflow` command on PATH belongs to a different package.

ffroliva/gflow-cli also installs a `gflow` (and `flow`) console script. With both
tools installed, whichever was installed last silently owns `gflow`.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

_FOREIGN_MARKERS = {"gflow_cli": "gflow-cli (ffroliva/gflow-cli)"}


def _read_head(path: Path, limit: int = 4096) -> str:
    try:
        with path.open("rb") as fh:
            return fh.read(limit).decode("utf-8", errors="replace")
    except OSError:
        return ""


def check_gflow_command(path_env: str | None = None) -> dict[str, Any]:
    """Return which file `gflow` resolves to, and a warning if it is not gflow-py.

    Only text entry-point scripts (macOS/Linux) can be inspected; on Windows `.exe`
    launchers the owner is reported as unknown and no warning is raised.
    """
    resolved = shutil.which("gflow", path=path_env if path_env is not None else os.environ.get("PATH"))
    report: dict[str, Any] = {"gflow_on_path": resolved}
    if not resolved:
        return report
    head = _read_head(Path(resolved))
    for marker, owner in _FOREIGN_MARKERS.items():
        if marker in head:
            report["gflow_command_conflict"] = (
                f"`gflow` on PATH ({resolved}) belongs to {owner}, not gflow-py. "
                "Use the `gflow-py` command instead, or reinstall gflow-py last."
            )
            return report
    return report
