"""Output naming shared by generation commands and batch resume."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..client import FlowClient
from ..types import MediaItem


def output_file_at(path: Path, position: int) -> Path:
    """Keep the requested filename for the first result. Positions are one-based."""
    if position == 1:
        return path
    return path.with_name(f"{path.stem}_{position}{path.suffix}")


async def serialize_results(
    client: FlowClient,
    items: list[MediaItem],
    *,
    download: bool,
    output: str | None,
) -> list[dict[str, Any]]:
    """Report the actual saved path for each item, retaining SDK directory naming."""
    path = Path(output).expanduser() if download and output else None
    if path is not None and path.is_dir():
        path = None
    rows = []
    for position, item in enumerate(items, start=1):
        row = item.to_dict()
        if download and item.download_url:
            target = output_file_at(path, position) if path is not None else output
            saved = await client.download_media(item, output_path=target)
            row["saved_path"] = str(saved)
        rows.append(row)
    return rows
