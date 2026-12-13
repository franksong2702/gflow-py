"""File batch storage. Keep the lock on a stable sibling across atomic replacements."""
from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .._file_lock import lock_exclusive
from ..exceptions import ValidationError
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


@contextmanager
def exclusive_checkpoint(path: Path | None) -> Iterator[None]:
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
            raise ValidationError("Batch checkpoint busy. Wait for the current operation to finish.") from exc
        yield
    finally:
        os.close(fd)
