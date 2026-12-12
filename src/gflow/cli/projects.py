"""Project management commands."""

from __future__ import annotations

from typing import Any

import click
from rich.table import Table

from ..paths import (
    get_active_profile,
    save_context,
)


from ._common import CliState, _emit_json, _run, cli, console


# ── Project Commands ─────────────────────────────────────────────────────────


@cli.command("list")
@click.option("-n", "--limit", default=25, show_default=True, help="Maximum projects to return.")
@click.pass_obj
def cmd_list(state: CliState, limit: int) -> None:
    """List Google Flow projects."""
    async def _do() -> list[dict[str, Any]]:
        async with state.make_client() as client:
            projs = await client.list_projects(limit=limit)
            return [p.to_dict() for p in projs]

    items = _run(_do())
    if state.as_json:
        _emit_json(items)
        return
    table = Table(title="Google Flow Projects")
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Title", style="bold")
    table.add_column("Created (UTC)")
    for p in items:
        created = (p["created_at"] or "")[:19].replace("T", " ")
        table.add_row(p["id"], p["title"], created)
    console.print(table)


@cli.command("create")
@click.argument("title")
@click.option("--use/--no-use", default=True, show_default=True, help="Set newly created project as active.")
@click.pass_obj
def cmd_create(state: CliState, title: str, use: bool) -> None:
    """Create a new Google Flow project."""
    async def _do() -> dict[str, Any]:
        state.check_write(render=False)
        prof = get_active_profile(state.profile)
        async with state.make_client() as client:
            proj = await client.create_project(title)
            if use:
                save_context({"project_id": proj.id, "project_title": proj.title}, prof)
            return proj.to_dict()

    data = _run(_do())
    if state.as_json:
        _emit_json(data)
        return
    console.print(f"[bold green]Created project:[/bold green] {data['title']} ({data['id']})")


@cli.command("rename")
@click.argument("new_title")
@click.option("-P", "--project", default=None, help="Target project ID (default: active project).")
@click.pass_obj
def cmd_rename(state: CliState, new_title: str, project: str | None) -> None:
    """Rename a Google Flow project."""
    async def _do() -> dict[str, Any]:
        state.check_write(render=False)
        async with state.make_client() as client:
            proj = await client.rename_project(project or "", new_title)
            return proj.to_dict()

    data = _run(_do())
    if state.as_json:
        _emit_json(data)
        return
    console.print(f"[green]Renamed project to:[/green] {data['title']} ({data['id']})")


@cli.command("delete")
@click.argument("project_id")
@click.option("-y", "--yes", is_flag=True, help="Skip confirmation prompt.")
@click.pass_obj
def cmd_delete(state: CliState, project_id: str, yes: bool) -> None:
    """Delete a Google Flow project."""
    if not yes:
        click.confirm(f"Delete Google Flow project {project_id}?", abort=True)

    async def _do() -> str:
        state.check_write(render=False)
        async with state.make_client() as client:
            pid = await client.resolve_project_id(project_id)
            await client.delete_project(pid)
            return pid

    deleted_id = _run(_do())
    if state.as_json:
        _emit_json({"deleted": True, "project_id": deleted_id})
    else:
        console.print(f"[yellow]Deleted project:[/yellow] {deleted_id}")
