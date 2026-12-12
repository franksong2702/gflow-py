"""Scene Builder commands."""

from __future__ import annotations

from typing import Any

import click
from rich.table import Table

from ..paths import (
    get_default_output_dir,
)


from ._common import CliState, _emit_json, _run, cli, console


# ── Scene Builder Commands ───────────────────────────────────────────────────


@cli.group("scene")
def grp_scene() -> None:
    """Scene Builder — create multi-shot timelines, trim/reorder clips, and stitch MP4s."""


@grp_scene.command("list")
@click.option("-P", "--project", default=None)
@click.pass_obj
def cmd_scene_list(state: CliState, project: str | None) -> None:
    """List Scene Builder timelines in a project."""
    async def _do() -> list[dict[str, Any]]:
        async with state.make_client() as client:
            scenes = await client.list_scenes(project)
            return [s.to_dict() for s in scenes]

    scenes = _run(_do())
    if state.as_json:
        _emit_json(scenes)
        return
    table = Table(title=f"Scenes ({len(scenes)})")
    table.add_column("Scene ID", style="cyan")
    table.add_column("Title", style="bold")
    table.add_column("Aspect")
    table.add_column("Clips", justify="right")
    for s in scenes:
        table.add_row(s["id"], s["title"], s["aspect_ratio"], str(s["clip_count"]))
    console.print(table)


@grp_scene.command("get")
@click.argument("scene_id")
@click.option("-P", "--project", default=None)
@click.pass_obj
def cmd_scene_get(state: CliState, scene_id: str, project: str | None) -> None:
    """Inspect clips and trim points inside a Scene Builder timeline."""
    async def _do() -> dict[str, Any]:
        async with state.make_client() as client:
            s = await client.get_scene(project, scene_id)
            return s.to_dict()

    s = _run(_do())
    if state.as_json:
        _emit_json(s)
        return
    console.print(f"[bold]{s['title']}[/bold] ({s['id']}) | Aspect: {s['aspect_ratio']} | Clips: {s['clip_count']}")
    table = Table()
    table.add_column("#", justify="right")
    table.add_column("Workflow ID", style="cyan")
    table.add_column("Primary Media ID", style="green")
    table.add_column("Trim Start")
    table.add_column("Trim End")
    for c in s["clips"]:
        table.add_row(
            str(c["position"]),
            c["workflow_id"],
            c["primary_media_id"] or "-",
            f"{c['start_time_seconds']}s" if c["start_time_seconds"] is not None else "-",
            f"{c['end_time_seconds']}s" if c["end_time_seconds"] is not None else "-",
        )
    console.print(table)


@grp_scene.command("create")
@click.argument("title")
@click.option("-P", "--project", default=None)
@click.option("--aspect", default="16:9", show_default=True, help="Scene aspect ratio: 16:9 or 9:16.")
@click.option("--clip", "clips", multiple=True, help="Initial workflow_id or media_id to include (repeatable).")
@click.pass_obj
def cmd_scene_create(
    state: CliState,
    title: str,
    project: str | None,
    aspect: str,
    clips: tuple[str, ...],
) -> None:
    """Create a new Scene Builder timeline."""
    async def _do() -> dict[str, Any]:
        state.check_write(render=False)
        async with state.make_client() as client:
            s = await client.create_scene(project, title, aspect_ratio=aspect, clip_ids=list(clips))
            return s.to_dict()

    data = _run(_do())
    if state.as_json:
        _emit_json(data)
        return
    console.print(f"[bold green]Created Scene:[/bold green] {data['title']} ([cyan]{data['id']}[/cyan]) with {data['clip_count']} clip(s).")


@grp_scene.command("add")
@click.argument("scene_id")
@click.argument("clip_ids", nargs=-1, required=True)
@click.option("-P", "--project", default=None)
@click.option("--position", default=None, type=int, help="Insert position (default: append).")
@click.option("--start", "start_time", default=None, type=float, help="Clip start trim seconds.")
@click.option("--end", "end_time", default=None, type=float, help="Clip end trim seconds.")
@click.pass_obj
def cmd_scene_add(
    state: CliState,
    scene_id: str,
    clip_ids: tuple[str, ...],
    project: str | None,
    position: int | None,
    start_time: float | None,
    end_time: float | None,
) -> None:
    """Add one or more clips (by media_id or workflow_id) to a Scene."""
    async def _do() -> dict[str, Any]:
        state.check_write(render=False)
        async with state.make_client() as client:
            s = await client.add_scene_clips(
                project,
                scene_id,
                list(clip_ids),
                position=position,
                start_time_seconds=start_time,
                end_time_seconds=end_time,
            )
            return s.to_dict()

    data = _run(_do())
    if state.as_json:
        _emit_json(data)
        return
    console.print(f"[green]Updated Scene {data['id']}:[/green] now {data['clip_count']} clip(s).")


@grp_scene.command("reorder")
@click.argument("scene_id")
@click.option("--from-index", required=True, type=int)
@click.option("--to-index", required=True, type=int)
@click.option("-P", "--project", default=None)
@click.pass_obj
def cmd_scene_reorder(state: CliState, scene_id: str, from_index: int, to_index: int, project: str | None) -> None:
    """Move a clip from one 0-based timeline position to another."""
    async def _do() -> dict[str, Any]:
        state.check_write(render=False)
        async with state.make_client() as client:
            s = await client.reorder_scene_clip(project, scene_id, from_index, to_index)
            return s.to_dict()

    data = _run(_do())
    if state.as_json:
        _emit_json(data)
        return
    console.print(f"[green]Reordered Scene {data['id']}.[/green]")


@grp_scene.command("trim")
@click.argument("scene_id")
@click.option("--index", "clip_index", required=True, type=int, help="0-based clip position in scene.")
@click.option("--start", "start_time", default=None, type=float, help="New start trim in seconds.")
@click.option("--end", "end_time", default=None, type=float, help="New end trim in seconds.")
@click.option("-P", "--project", default=None)
@click.pass_obj
def cmd_scene_trim(
    state: CliState,
    scene_id: str,
    clip_index: int,
    start_time: float | None,
    end_time: float | None,
    project: str | None,
) -> None:
    """Trim start/end in-out points of a clip inside a Scene."""
    async def _do() -> dict[str, Any]:
        state.check_write(render=False)
        async with state.make_client() as client:
            s = await client.trim_scene_clip(
                project,
                scene_id,
                clip_index,
                start_time_seconds=start_time,
                end_time_seconds=end_time,
            )
            return s.to_dict()

    data = _run(_do())
    if state.as_json:
        _emit_json(data)
        return
    console.print(f"[green]Trimmed clip #{clip_index} in Scene {data['id']}.[/green]")


@grp_scene.command("remove")
@click.argument("scene_id")
@click.option("--index", "clip_index", required=True, type=int, help="0-based clip position to remove.")
@click.option("-P", "--project", default=None)
@click.pass_obj
def cmd_scene_remove(state: CliState, scene_id: str, clip_index: int, project: str | None) -> None:
    """Remove a clip at 0-based index from a Scene."""
    async def _do() -> dict[str, Any]:
        state.check_write(render=False)
        async with state.make_client() as client:
            s = await client.remove_scene_clip(project, scene_id, clip_index)
            return s.to_dict()

    data = _run(_do())
    if state.as_json:
        _emit_json(data)
        return
    console.print(f"[yellow]Removed clip #{clip_index} from Scene {data['id']} ({data['clip_count']} remaining).[/yellow]")


@grp_scene.command("export")
@click.argument("scene_id")
@click.option("-P", "--project", default=None)
@click.option("-o", "--output", default=None, help="Output MP4 file path (defaults to ~/Downloads/gflow/).")
@click.pass_obj
def cmd_scene_export(state: CliState, scene_id: str, project: str | None, output: str | None) -> None:
    """Stitch and render a Scene Builder timeline into a single downloadable MP4."""

    target_out = output or str(get_default_output_dir() / f"gflow_scene_{scene_id[:8]}.mp4")

    async def _do() -> dict[str, Any]:
        state.check_write(render=True)
        async with state.make_client() as client:
            url, saved = await client.export_scene_mp4(project, scene_id, output_path=target_out)
            return {"scene_id": scene_id, "mp4_url": url, "saved_path": str(saved) if saved else None}

    data = _run(_do())
    if state.as_json:
        _emit_json(data)
        return
    console.print(f"[bold green]Exported Scene MP4![/bold green] Saved to: {data['saved_path']}")
