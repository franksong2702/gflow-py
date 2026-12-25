"""One gallery image. An unconfirmed upload is looked up, never sent twice by itself."""
from __future__ import annotations

from pathlib import Path

from . import _extension_host as bridge, _pacing
from ._batch import BatchStore, Row
from ._batch_lock import exclusive
from ._mcp_pause import check_profile
from ._story_bridge import MAX_PNG, asset_name, png_digest
from .exceptions import ValidationError
from .paths import _atomic_write_json


def upload(profile: str, project: str, file: Path, *, again: bool = False) -> Row:
    with file.open("rb") as f:
        data = f.read(MAX_PNG + 1)
    sha = png_digest(data)
    # Present while Flow may hold an image whose tile was never confirmed.
    sent = BatchStore(profile, project, "upload-" + sha).path.with_suffix(".upload")
    with exclusive(sent):
        if sent.exists() and not again:
            reply = bridge.control(profile, project, "lookup", sha=sha)
        else:
            _pacing.wait_for_slot(lambda: check_profile(profile, render=True))
            _atomic_write_json(sent, dict(asset=asset_name(sha)), durable=True)
            try:
                reply = bridge.control(profile, project, "upload", sha=sha, data=data)
            except ValidationError as exc:
                if exc.details.get("stage") in ("upload_file", "upload_zone", "upload_drop"):
                    sent.unlink(missing_ok=True)
                raise
        sent.unlink(missing_ok=True)
    return dict(asset=asset_name(sha), media_id=reply["media"], submitted=False)
