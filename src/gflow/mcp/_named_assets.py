"""Profile-local names for ready image and video media in one Flow project."""

from __future__ import annotations

import asyncio
import re
import sqlite3
import unicodedata
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any, Literal, NamedTuple

from pydantic import StrictInt

from ..exceptions import ERR_INTERNAL, GFlowError, NotFoundError, ValidationError
from ..paths import get_profile_dir
from ._batch_resolve import verify_ready
from ._errors import structured_tool
from ._toolctx import ToolContext

_Kind = Literal["image", "video"]
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_NAME = re.compile(r"[^\W_][\w.-]{0,63}")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS assets (
    profile TEXT NOT NULL,
    project_id TEXT NOT NULL,
    name TEXT NOT NULL,
    media_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('image', 'video')),
    revision INTEGER NOT NULL,
    PRIMARY KEY (profile, project_id, name)
)
"""
_STALE = "Binding revision changed. Read flow_asset_lookup and retry with its revision."


class _Key(NamedTuple):
    profile: str
    project_id: str
    name: str


class _Binding(NamedTuple):
    media_id: str
    kind: _Kind
    revision: int


def _uuid(value: str, field: str) -> str:
    if not _UUID.fullmatch(value):
        raise ValidationError(f"{field} must be a full Flow UUID.")
    return value.lower()


def _asset_key(profile: str, project_id: str, name: str) -> _Key:
    name = unicodedata.normalize("NFC", name)
    if not _NAME.fullmatch(name):
        raise ValidationError(
            "Choose a 1–64 character name starting with a letter or digit and using only "
            "Unicode letters, digits, dots, underscores or hyphens."
        )
    return _Key(profile, _uuid(project_id, "project_id"), name)


def _select(db: sqlite3.Connection, key: _Key) -> _Binding | None:
    row = db.execute(
        "SELECT media_id, kind, revision FROM assets WHERE profile = ? AND project_id = ? AND name = ?", key,
    ).fetchone()
    return _Binding(*row) if row else None


def _read(path: Path, key: _Key) -> _Binding:
    if path.is_file():
        with closing(sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True)) as db:
            # A concurrent first bind may have opened the database without committing the schema.
            if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'assets'").fetchone():
                binding = _select(db, key)
                if binding:
                    return binding
    raise NotFoundError("No named asset for this profile, project and name.")


def _write(
    path: Path, key: _Key, media_id: str, kind: _Kind, expected_revision: int | None,
) -> _Binding:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(_SCHEMA)
        previous = _select(db, key)
        if expected_revision is not None and (previous is None or previous.revision != expected_revision):
            raise ValidationError(_STALE)
        if previous and (previous.media_id, previous.kind) == (media_id, kind):
            return previous
        if previous and expected_revision is None:
            raise ValidationError("Replacing a named asset requires expected_revision from flow_asset_lookup.")
        binding = _Binding(media_id, kind, previous.revision + 1 if previous else 1)
        db.execute(
            """
            INSERT INTO assets (profile, project_id, name, media_id, kind, revision) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (profile, project_id, name) DO UPDATE SET
                media_id = excluded.media_id, kind = excluded.kind, revision = excluded.revision
            """,
            (*key, *binding),
        )
        return binding


async def _local(operation: Callable[..., _Binding], *args: Any) -> _Binding:
    # A second writer may hold a SQLite lock. Keep the MCP event loop available.
    try:
        return await asyncio.to_thread(operation, *args)
    except (sqlite3.Error, OSError) as exc:
        raise GFlowError(
            "Named asset store unavailable. Check the profile directory and read the binding before retrying.",
            error_code=ERR_INTERNAL, charged="no", retriable=False, next_action="none",
        ) from exc


def register(ctx: ToolContext) -> None:
    profile = ctx.resolved_profile

    @ctx.mcp.tool()
    @structured_tool
    async def flow_asset_bind(
        project_id: str,
        name: str,
        media_id: str,
        kind: _Kind,
        expected_revision: StrictInt | None = None,
    ) -> dict[str, Any]:
        """Bind a completed Flow asset UUID to an exact local name. Supply the current revision to replace it."""
        key = _asset_key(profile, project_id, name)
        media_id = _uuid(media_id, "media_id")
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 1):
            raise ValidationError("expected_revision must be a positive integer.")
        await verify_ready(ctx, key.project_id, kind, [media_id])
        path = get_profile_dir(profile) / "named_assets.sqlite3"
        binding = await _local(_write, path, key, media_id, kind, expected_revision)
        return {**key._asdict(), **binding._asdict()}

    @ctx.mcp.tool()
    @structured_tool
    async def flow_asset_lookup(project_id: str, name: str) -> dict[str, Any]:
        """Verify an exact local asset name and return the reusable Flow UUID, kind, and binding revision."""
        key = _asset_key(profile, project_id, name)
        path = get_profile_dir(profile, create=False) / "named_assets.sqlite3"
        binding = await _local(_read, path, key)
        try:
            await verify_ready(ctx, key.project_id, binding.kind, [binding.media_id])
        except NotFoundError:
            raise NotFoundError(
                "The named asset is no longer available in Flow.",
                details={"revision": binding.revision},
            ) from None
        except ValidationError as exc:
            exc.details["revision"] = binding.revision
            raise
        if await _local(_read, path, key) != binding:
            raise ValidationError(_STALE)
        return {**key._asdict(), **binding._asdict()}
