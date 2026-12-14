"""File batch storage. Keep the lock on a stable sibling across atomic replacements."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .._batch_lock import exclusive as exclusive_checkpoint  # noqa: F401
from ._render_checkpoint import reconcile, validate_checkpoint


def checkpoint_path(manifest: dict[str, Any], source: str) -> Path | None:
    if manifest.get("state_file"):
        return Path(str(manifest["state_file"])).expanduser()
    if source.strip() != "-":
        return Path(f"{Path(source).expanduser()}.state.json")
    return None


def read_checkpoint(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {"scopes": {}}
    if path.is_symlink():
        raise reconcile()
    try:
        return validate_checkpoint(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {"scopes": {}}
    except (OSError, ValueError) as exc:
        raise reconcile() from exc
