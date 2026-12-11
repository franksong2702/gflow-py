"""Project listing, resolution, CRUD and contents."""

from __future__ import annotations


from .._proto import (
    RPC_CREATE_PROJECT,
    RPC_DELETE_PROJECT,
    RPC_GET_PROJECT,
    RPC_LIST_PROJECTS,
    RPC_PROJECT_TILES,
    RPC_UPDATE_PROJECT,
    build_create_project_req,
    build_rename_project_req,
    parse_project,
    parse_project_contents,
    parse_project_list,
)

from ..exceptions import (
    GenerationError,
    NotFoundError,
    ValidationError,
)
from ..paths import load_context
from ..types import (
    Project,
    ProjectContents,
)


from ._base import ClientBase


class _ProjectsMixin(ClientBase):
    # ── Projects ─────────────────────────────────────────────────────────────

    async def list_projects(self, limit: int = 30) -> list[Project]:
        payload = ["projects/*", max(1, min(limit, 100)), None, None, None, None, [1]]
        raw = await self._rpc.call(RPC_LIST_PROJECTS, payload)
        return parse_project_list(raw)

    async def resolve_project_id(self, project_id_or_prefix: str | None = None) -> str:
        """Resolve an explicit ID, partial prefix, or the profile's active project context."""
        target = (project_id_or_prefix or "").strip()
        if not target:
            ctx = load_context(self._profile)
            target = str(ctx.get("project_id") or "").strip()
            if not target:
                raise ValidationError(
                    "No project specified and no active project set. "
                    "Pass --project <id> or run 'gflow use <project_id>' first."
                )

        # Full UUID fast-path
        if len(target) == 36 and target.count("-") == 4:
            return target

        projects = await self.list_projects(limit=50)
        matches = [
            p for p in projects if p.id.startswith(target) or p.title.lower() == target.lower()
        ]
        if len(matches) == 1:
            return matches[0].id
        if len(matches) > 1:
            summary = ", ".join(f"{p.id[:8]} ({p.title})" for p in matches[:5])
            raise ValidationError(
                f"Ambiguous project prefix {target!r} matched {len(matches)} projects: {summary}"
            )
        return target

    async def get_project(self, project_id: str) -> Project:
        pid = await self.resolve_project_id(project_id)
        raw = await self._rpc.call(RPC_GET_PROJECT, [f"tools/PINHOLE/projects/{pid}"])
        proj = parse_project(raw)
        if not proj:
            raise NotFoundError(f"Project {pid!r} not found.")
        return proj

    async def create_project(self, title: str) -> Project:
        req = build_create_project_req(title.strip() or "Untitled project")
        raw = await self._rpc.call(RPC_CREATE_PROJECT, req)
        proj = parse_project(raw)
        if not proj:
            raise GenerationError(f"Unexpected create_project response: {raw}")
        return proj

    async def rename_project(self, project_id: str, new_title: str) -> Project:
        pid = await self.resolve_project_id(project_id)
        req = build_rename_project_req(pid, new_title.strip())
        await self._rpc.call(RPC_UPDATE_PROJECT, req)
        return await self.get_project(pid)

    async def delete_project(self, project_id: str) -> bool:
        pid = await self.resolve_project_id(project_id)
        await self._rpc.call(RPC_DELETE_PROJECT, [f"projects/{pid}"])
        return True

    async def get_project_contents(self, project_id: str | None = None) -> ProjectContents:
        pid = await self.resolve_project_id(project_id)
        raw = await self._rpc.call(
            RPC_PROJECT_TILES,
            [f"projects/{pid}", None, None, None, [1]],
            source_path=f"/project/{pid}",
        )
        return parse_project_contents(pid, raw)
