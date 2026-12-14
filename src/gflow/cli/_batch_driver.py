"""Direct SDK transport. No MCP imports, server process or JobStore."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, AsyncExitStack, nullcontext
from typing import Any

from .._batch import BatchStore, Row
from .._batch_engine import Driver, run
from .._batch_lock import exclusive
from .._batch_resolve import resolve
from ..client import FlowClient
from ..exceptions import ValidationError
from ..paths import get_active_profile
from ..types import MediaItem
from ._batch_state import checkpoint_path
from ._common import CliState


def _result(items: list[MediaItem], ids: list[str] | None = None) -> Row:
    returned = [m.id for m in items]
    status = "running"
    if any(m.status == "failed" for m in items):
        status = "failed"
    elif items and all(m.status == "completed" and m.download_url for m in items):
        status = "completed"
    if ids is not None and status != "failed":
        if len(returned) != len(set(returned)) or not set(returned) <= set(ids):
            status = "uncertain"
        elif len(ids) != len(returned):
            status = "running"
    return {"media_ids": ids if ids is not None else returned, "status": status,
            "items": [{"media_id": m.id, "status": m.status, "download_url": m.download_url} for m in items]}


class SDKDriver(Driver):
    def __init__(self, state: CliState, get_client: Callable[[], Awaitable[FlowClient]]):
        self.state = state
        self.get_client = get_client
        self.items: list[MediaItem] = []
        self.wait = False

    async def client(self) -> FlowClient:
        return await self.get_client()

    def guard(self, count: int = 0) -> AbstractContextManager[Any]:
        self.state.check_write(render=count > 0)
        return nullcontext()

    async def submit(self, row: Row, args: Row) -> Row:
        self.state.check_write(render=True)
        client = await self.client()
        opts = dict(args)
        project = opts.pop("project_id")
        prompt = opts.pop("prompt")
        op = row["op"]
        opts.setdefault("wait", False)
        for name in ("start_frame", "end_frame", "base_image"):
            if name + "_media_id" in opts:
                opts[name] = opts.pop(name + "_media_id")
        if "reference_media_ids" in opts:
            opts["references"] = opts.pop("reference_media_ids")
        if op != "extend_video":
            opts["count"] = row["count"]
        positional = [project]
        if op in {"edit_video", "extend_video"}:
            positional.append(opts.pop("video_media_id"))
        if op not in {"edit_video", "extend_video", "generate_image", "generate_video"}:
            raise ValidationError("Unsupported batch operation.")
        self.items = await getattr(client, op)(*positional, prompt, **opts)
        return _result(self.items)

    async def poll(self, row: Row) -> Row:
        self.state.check_write(render=False)
        ids = row["media_ids"]
        client = await self.client()
        if self.wait and row["op"] == "generate_image":
            self.items = await client.poll_media(ids, wait=True, timeout=180)
        else:
            self.items = await client.poll_media(ids, wait=self.wait)
        result = _result(self.items, ids)
        if result["status"] == "completed":
            indexed = {m.id: m for m in self.items}
            self.items = [indexed[mid] for mid in ids]
        return {**result, "job_id": row.get("job_id")}


def named_identity(manifest: Row, project: str | None) -> tuple[str, str]:
    key = manifest["batch_key"]
    pid = project or manifest.get("project_id")
    if not isinstance(key, str) or not isinstance(pid, str):
        raise ValidationError("Named batches require a batch_key and explicit project ID.")
    if set(manifest) - {"batch_key", "project_id", "steps", "max_credits"}:
        raise ValidationError("Named plans accept only batch_key, project_id, steps and max_credits.")
    if not key.strip() or not pid.strip() or pid != pid.strip():
        raise ValidationError("Use a nonempty batch_key and project ID.")
    return key, pid


def named_store(state: CliState, manifest: Row, source: str, project: str | None) -> tuple[BatchStore, str]:
    key, pid = named_identity(manifest, project)
    path = checkpoint_path(manifest, source)
    if path and (path.exists() or path.is_symlink()):
        raise ValidationError("An existing CLI sidecar cannot be converted by adding batch_key. Keep the original plan.")
    state.profile = get_active_profile(state.profile)
    return BatchStore(state.profile, pid, key, source="cli"), pid


def session_driver(state: CliState, stack: AsyncExitStack) -> SDKDriver:
    client: FlowClient | None = None

    async def get() -> FlowClient:
        nonlocal client
        if client is None:
            client = await stack.enter_async_context(state.make_client())
        return client

    return SDKDriver(state, get)


async def named_run(state: CliState, manifest: Row, source: str, project: str | None,
                    resume: bool | None, revision: int | None) -> Row:
    store, pid = named_store(state, manifest, source, project)
    if resume is False or (revision is not None and not resume):
        raise ValidationError("Use --resume for an existing named plan. A fresh plan needs a new batch_key.")
    with exclusive(store.path):
        async with AsyncExitStack() as stack:
            return await run(session_driver(state, stack), store, pid, manifest["steps"],
                             bool(resume), revision, manifest.get("max_credits"))


async def named_resolve(state: CliState, manifest: Row, source: str, project: str | None,
                        step: str, revision: str, action: str, ids: list[str], partial: bool) -> Row:
    store, pid = named_store(state, manifest, source, project)
    if not revision.isdecimal() or len(revision) > 18:
        raise ValidationError("Use the numeric revision returned by batch-status.")
    with exclusive(store.path):
        async with AsyncExitStack() as stack:
            return await resolve(session_driver(state, stack), store, pid, step, int(revision), action, ids or None, partial)
