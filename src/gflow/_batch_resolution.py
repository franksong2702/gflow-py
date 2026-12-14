"""Transport-independent rules for reconciling a single blocked batch step."""
from __future__ import annotations

from collections.abc import Awaitable, Callable

from .exceptions import ValidationError
from .types import MediaItem, ProjectContents


def check_action(status: str, action: str) -> None:
    allowed = {"failed": {"retry"}, "uncertain": {"found", "missing"}, "submitting": {"found", "missing"}}
    if action not in allowed.get(status, set()):
        raise ValidationError("Action does not match the current step status.")


def check_outputs(ids: list[str], count: int, partial: bool, used: set[str]) -> None:
    if used.intersection(ids):
        raise ValidationError("Media already belongs to another step in this batch.")
    if not ids or len(set(ids)) != len(ids) or any(not i or i != i.strip() for i in ids):
        raise ValidationError("Provide distinct, nonempty media IDs.")
    if len(ids) > count or (len(ids) < count and not partial):
        raise ValidationError("Output count mismatch. Accept fewer results only with accept_partial=true.")


def verify_membership(contents: ProjectContents, project_id: str, ids: set[str]) -> None:
    members = {m.id for m in contents.media if not m.project_id or m.project_id == project_id}
    if contents.project_id != project_id or not ids <= members:
        raise ValidationError("Could not verify project membership. Check project media before resolving.")


async def verify_media(
    project_id: str, expected: str, ids: list[str],
    read: Callable[[str], Awaitable[MediaItem]],
    contents: Callable[[str], Awaitable[ProjectContents]],
) -> None:
    unscoped = set()
    for mid in ids:
        item = await read(mid)
        if item.id != mid or item.media_type != expected:
            raise ValidationError("Media ID or kind does not match the expected asset.")
        if not item.project_id:
            unscoped.add(mid)
        elif item.project_id != project_id:
            raise ValidationError("Media belongs to a different project.")
        if item.status != "completed" or not item.download_url:
            raise ValidationError("Only finished, downloadable media can resolve a step.")
    if unscoped:
        verify_membership(await contents(project_id), project_id, unscoped)


def settled_outcome(ids: list[str], count: int, failed_ids: list[str], completed_ids: list[str]) -> str:
    """Only a complete set of distinct failures permits a retry."""
    unique = set(ids)
    if len(unique) == len(ids) == count and unique <= set(failed_ids) and not unique.intersection(completed_ids):
        return "failed"
    return "uncertain"
