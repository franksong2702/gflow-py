"""Media, upload, generation, upscale and download commands."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import click
from rich.table import Table

from ..paths import (
    get_default_output_dir,
)


from ._common import CliState, _emit_json, _run, cli, console


@cli.command("upscale-image")
@click.argument("media_id")
@click.option("-P", "--project", default=None, help="Project ID (default: active project).")
@click.option("--scale", type=click.Choice(["2k", "4k"]), default="2k", show_default=True, help="Target image resolution.")
@click.option("-o", "--output", default=None, help="Output file path or directory.")
@click.option("--max-credits", default=None, type=int, help="Abort before submit if estimated cost exceeds this budget (or set GFLOW_MAX_CREDITS).")
@click.pass_obj
def cmd_upscale_image(state: CliState, media_id: str, project: str | None, scale: str, output: str | None, max_credits: int | None) -> None:
    """Synchronously upscale a Flow image to 2K (0 Veo credits) or 4K via SPrCad."""
    async def _do() -> dict[str, Any]:
        async with state.make_client() as client:
            dest = Path(output) if output else (get_default_output_dir() / f"{media_id}_{scale}")
            res = await client.upsample_image(project, media_id, scale=scale, output_path=dest, max_credits=max_credits)
            return {k: v for k, v in res.items() if k != "data"}

    result = _run(_do())
    if state.as_json:
        _emit_json(result)
        return
    console.print(
        f"[bold green]Upscaled image ({result['scale'].upper()})![/bold green] "
        f"Saved to [cyan]{result['saved_path']}[/cyan] ({result['bytes']:,} bytes)"
    )


@cli.command("image-layers")
@click.argument("media_id")
@click.option("-P", "--project", default=None, help="Project ID (default: active project).")
@click.option("--prompt", default=None, help="Optional layer extraction prompt.")
@click.option("-d", "--download", is_flag=True, help="Download all layer PNG/JPEG files locally.")
@click.option("-o", "--output", default=None, help="Output directory when --download is set.")
@click.pass_obj
def cmd_image_layers(
    state: CliState,
    media_id: str,
    project: str | None,
    prompt: str | None,
    download: bool,
    output: str | None,
) -> None:
    """Decompose an image into full-canvas raster layers (b7qELb, 0 Veo credits, paid Google AI plan)."""
    async def _do() -> list[dict[str, Any]]:
        async with state.make_client() as client:
            layers = await client.decompose_image_layers(project, media_id, prompt=prompt)
            out_rows: list[dict[str, Any]] = []
            out_dir = Path(output) if output else (get_default_output_dir() / f"{media_id}_layers")
            if download:
                out_dir.mkdir(parents=True, exist_ok=True)
            for layer in layers:
                row = layer.to_dict()
                if download and layer.download_url:
                    ext = ".jpg" if "jpeg" in layer.mime_type else ".png"
                    saved = await client.download_url(layer.download_url, out_dir / f"layer_{layer.index:02d}{ext}")
                    row["saved_path"] = str(saved)
                out_rows.append(row)
            return out_rows

    rows = _run(_do())
    if state.as_json:
        _emit_json(rows)
        return
    table = Table(title=f"Decomposed Image Layers ({len(rows)})")
    table.add_column("#", justify="right")
    table.add_column("Media ID", style="cyan")
    table.add_column("MIME")
    table.add_column("Size", justify="right")
    table.add_column("Saved / URL")
    for r in rows:
        sz = f"{r['width']}x{r['height']}" if r.get("width") and r.get("height") else "-"
        loc = r.get("saved_path") or (r.get("download_url") or "-")
        table.add_row(str(r["index"]), r["media_id"], r["mime_type"], sz, str(loc))
    console.print(table)



# ── Media, Upload, Generation & Download Commands ────────────────────────────


@cli.command("media")
@click.option("-P", "--project", default=None, help="Project ID (default: active project).")
@click.option("--type", "media_type", type=click.Choice(["all", "video", "image"]), default="all")
@click.option("--limit", default=None, type=click.IntRange(min=1), help="Maximum number of media items to show.")
@click.pass_obj
def cmd_media(state: CliState, project: str | None, media_type: str, limit: int | None) -> None:
    """List generated and uploaded media assets in a project."""
    async def _do() -> dict[str, Any]:
        async with state.make_client() as client:
            contents = await client.get_project_contents(project)
            items = contents.media
            if media_type != "all":
                items = [m for m in items if m.media_type == media_type]
            if limit is not None:
                items = items[:limit]
            return {"project_id": contents.project_id, "media": [m.to_dict() for m in items]}

    data = _run(_do())
    if state.as_json:
        _emit_json(data)
        return
    table = Table(title=f"Media Assets in Project {data['project_id'][:8]} ({len(data['media'])})")
    table.add_column("Media ID", style="cyan", no_wrap=True)
    table.add_column("Type", style="magenta")
    table.add_column("Status")
    table.add_column("Model")
    table.add_column("Dur/Dim", justify="right")
    table.add_column("Prompt")
    for m in data["media"]:
        spec = (
            f"{m['duration_seconds']}s"
            if m["duration_seconds"]
            else (f"{m['width']}x{m['height']}" if m["width"] else "-")
        )
        prompt = (m["prompt"] or "-")[:48]
        table.add_row(m["id"], m["media_type"], m["status"], m["model_key"] or "-", spec, prompt)
    console.print(table)


@cli.command("upload")
@click.argument("image_paths", nargs=-1, required=True, type=click.Path(exists=True))
@click.option("-P", "--project", default=None, help="Project ID (default: active project).")
@click.pass_obj
def cmd_upload(state: CliState, image_paths: tuple[str, ...], project: str | None) -> None:
    """Upload one or more local reference/frame images in a single warm browser session."""
    async def _do() -> list[dict[str, Any]]:
        async with state.make_client() as client:
            if len(image_paths) == 1:
                item = await client.upload_image(project, image_paths[0])
                return [item.to_dict()]
            items = await client.upload_images(project, list(image_paths))
            return [it.to_dict() for it in items]

    data = _run(_do())
    if state.as_json:
        _emit_json(data[0] if len(data) == 1 else data)
        return
    if len(data) == 1:
        console.print(f"[bold green]Uploaded image![/bold green] Media ID: [cyan]{data[0]['id']}[/cyan]")
    else:
        for idx, entry in enumerate(data, start=1):
            console.print(
                f"[bold green]Uploaded image [{idx}/{len(data)}]![/bold green] Media ID: [cyan]{entry['id']}[/cyan]"
            )


@cli.command("upload-video")
@click.argument("video_path", type=click.Path(exists=True))
@click.option("-P", "--project", default=None, help="Project ID (default: active project).")
@click.option("--trim-start", default=None, type=float, help="Optional trim start in seconds.")
@click.option("--trim-end", default=None, type=float, help="Optional trim end in seconds.")
@click.option("--wait/--no-wait", default=True, show_default=True, help="Wait for server-side video processing.")
@click.pass_obj
def cmd_upload_video(
    state: CliState,
    video_path: str,
    project: str | None,
    trim_start: float | None,
    trim_end: float | None,
    wait: bool,
) -> None:
    """Upload a local video clip (MP4/MOV/WebM, <= 100 MiB) into a Google Flow project."""
    async def _do() -> dict[str, Any]:
        async with state.make_client() as client:
            item = await client.upload_video(
                project,
                video_path,
                trim_start_seconds=trim_start,
                trim_end_seconds=trim_end,
                wait=wait,
            )
            return item.to_dict()

    data = _run(_do())
    if state.as_json:
        _emit_json(data)
        return
    dur_str = f" ({data['duration_seconds']}s)" if data.get("duration_seconds") else ""
    console.print(
        f"[bold green]Uploaded video![/bold green] Media ID: [cyan]{data['id']}[/cyan] ({data['status']}){dur_str}"
    )


@cli.command("frame-save")
@click.argument("video_media_id")
@click.option("--at", "timestamp", default=0.0, show_default=True, type=float, help="Timestamp in seconds.")
@click.option("-P", "--project", default=None, help="Project ID (default: active project).")
@click.pass_obj
def cmd_frame_save(state: CliState, video_media_id: str, timestamp: float, project: str | None) -> None:
    """Extract a frame from an existing Flow video clip as a reusable image asset."""
    async def _do() -> dict[str, Any]:
        async with state.make_client() as client:
            item = await client.save_video_frame(project, video_media_id, timestamp)
            return item.to_dict()

    data = _run(_do())
    if state.as_json:
        _emit_json(data)
        return
    console.print(f"[bold green]Saved frame at {timestamp}s![/bold green] Image Media ID: [cyan]{data['id']}[/cyan]")


@cli.group("generate")
def grp_generate() -> None:
    """Generate Nano Banana images or Veo 3.1 / Omni 1.2 videos."""


@grp_generate.command("image")
@click.argument("prompt")
@click.option("-P", "--project", default=None, help="Project ID (default: active project).")
@click.option("--model", default="3", show_default=True, help="Model: 3 (Nano Banana 3), pro (Nano Banana Pro), 2.1 (Beluga), lite, or raw key.")
@click.option("--aspect", default="16:9", show_default=True, help="Aspect ratio: 16:9, 9:16, 1:1, 4:3, 3:4.")
@click.option("-n", "--count", default=1, show_default=True, type=int, help="Number of images (1..4).")
@click.option("--ref", "refs", multiple=True, help="Reference image media_id or local path (repeatable).")
@click.option("--base-image", default=None, help="Base image media_id or local path to transform.")
@click.option("--seed", default=None, type=int, help="Optional RNG seed.")
@click.option("--max-credits", default=None, type=int, help="Abort before submit if estimated cost exceeds this budget (or set GFLOW_MAX_CREDITS).")
@click.option("--wait/--no-wait", default=True, show_default=True, help="Wait for generation to complete.")
@click.option("-d", "--download", is_flag=True, help="Automatically download generated image(s).")
@click.option("-o", "--output", default=None, help="Output file or directory when --download is set.")
@click.pass_obj
def cmd_generate_image(
    state: CliState,
    prompt: str,
    project: str | None,
    model: str,
    aspect: str,
    count: int,
    refs: tuple[str, ...],
    base_image: str | None,
    seed: int | None,
    max_credits: int | None,
    wait: bool,
    download: bool,
    output: str | None,
) -> None:
    """Generate Nano Banana images from text and optional reference images."""
    async def _do() -> list[dict[str, Any]]:
        async with state.make_client() as client:
            items = await client.generate_image(
                project,
                prompt,
                model=model,
                aspect_ratio=aspect,
                count=count,
                references=list(refs) if refs else None,
                base_image=base_image,
                seed=seed,
                max_credits=max_credits,
                wait=wait,
            )
            out_list: list[dict[str, Any]] = []
            for it in items:
                d = it.to_dict()
                if download and it.download_url:
                    saved = await client.download_media(it, output_path=output)
                    d["saved_path"] = str(saved)
                out_list.append(d)
            return out_list

    results = _run(_do())
    if state.as_json:
        _emit_json(results)
        return
    for r in results:
        console.print(f"[bold green]Image:[/bold green] [cyan]{r['id']}[/cyan] ({r['status']})")
        if r.get("saved_path"):
            console.print(f"  Saved: {r['saved_path']}")
        elif r.get("download_url"):
            console.print(f"  URL: {r['download_url']}")


@grp_generate.command("video")
@click.argument("prompt")
@click.option("-P", "--project", default=None, help="Project ID (default: active project).")
@click.option("--model", default="fast", show_default=True, help="Model: fast, quality, lite, omni (Omni 1.2 Flash), or raw key.")
@click.option("--aspect", default="16:9", show_default=True, help="Aspect ratio: 16:9, 9:16, 1:1.")
@click.option("--resolution", default="720p", show_default=True, help="Resolution: 720p, 1080p, 4k, 360p.")
@click.option("--duration", default=8, show_default=True, type=int, help="Target duration in seconds (e.g. 4, 6, 8).")
@click.option("-n", "--count", default=1, show_default=True, type=int, help="Number of videos (1..4).")
@click.option("--start-frame", default=None, help="First-frame image media_id or local file path.")
@click.option("--end-frame", default=None, help="Last-frame image media_id or local file path (enables Start+End Frame mode).")
@click.option("--ref", "refs", multiple=True, help="Reference ingredient image media_id or local path (repeatable).")
@click.option("--scene", "scene_id", default=None, help="Directly attach generated clip to this Scene ID.")
@click.option("--max-credits", default=None, type=int, help="Abort before submit if estimated cost exceeds this budget (or set GFLOW_MAX_CREDITS).")
@click.option("--wait/--no-wait", default=True, show_default=True, help="Poll until video finishes rendering.")
@click.option("-d", "--download", is_flag=True, help="Download completed MP4 locally.")
@click.option("-o", "--output", default=None, help="Output file or folder when --download is set.")
@click.pass_obj
def cmd_generate_video(
    state: CliState,
    prompt: str,
    project: str | None,
    model: str,
    aspect: str,
    resolution: str,
    duration: int,
    count: int,
    start_frame: str | None,
    end_frame: str | None,
    refs: tuple[str, ...],
    scene_id: str | None,
    max_credits: int | None,
    wait: bool,
    download: bool,
    output: str | None,
) -> None:
    """Generate Veo 3.1 or Omni 1.2 video (Text, Start-Frame, Start+End Frames, or Multi-Reference)."""
    async def _do() -> list[dict[str, Any]]:
        async with state.make_client() as client:
            items = await client.generate_video(
                project,
                prompt,
                model=model,
                aspect_ratio=aspect,
                resolution=resolution,
                duration_seconds=duration,
                count=count,
                start_frame=start_frame,
                end_frame=end_frame,
                references=list(refs) if refs else None,
                scene_id=scene_id,
                max_credits=max_credits,
                wait=wait,
            )
            out_list: list[dict[str, Any]] = []
            for it in items:
                d = it.to_dict()
                if download and it.download_url:
                    saved = await client.download_media(it, output_path=output)
                    d["saved_path"] = str(saved)
                out_list.append(d)
            return out_list

    results = _run(_do())
    if state.as_json:
        _emit_json(results)
        return
    for r in results:
        console.print(f"[bold green]Video:[/bold green] [cyan]{r['id']}[/cyan] ({r['status']})")
        if r.get("saved_path"):
            console.print(f"  Saved MP4: {r['saved_path']}")
        elif r.get("download_url"):
            console.print(f"  MP4 URL: {r['download_url']}")


@cli.command("extend")
@click.argument("video_media_id")
@click.argument("prompt")
@click.option("-P", "--project", default=None, help="Project ID (default: active project).")
@click.option("--model", default="fast", show_default=True, help="Model: fast, quality, lite, omni (Omni 1.2 Flash), or raw key.")
@click.option("--aspect", default="16:9", show_default=True, help="Aspect ratio: 16:9 or 9:16.")
@click.option("--resolution", default="720p", show_default=True, help="Resolution: 720p or 360p.")
@click.option("--duration", default=8, show_default=True, type=int, help="Extension duration in seconds (3..10 for Omni 1.2 Flash).")
@click.option("--ref", "refs", multiple=True, help="Optional reference image media_id or path.")
@click.option("--max-credits", default=None, type=int, help="Abort before submit if estimated cost exceeds this budget (or set GFLOW_MAX_CREDITS).")
@click.option("--wait/--no-wait", default=True, show_default=True)
@click.option("-d", "--download", is_flag=True, help="Download extended MP4 locally.")
@click.option("-o", "--output", default=None)
@click.pass_obj
def cmd_extend(
    state: CliState,
    video_media_id: str,
    prompt: str,
    project: str | None,
    model: str,
    aspect: str,
    resolution: str,
    duration: int,
    refs: tuple[str, ...],
    max_credits: int | None,
    wait: bool,
    download: bool,
    output: str | None,
) -> None:
    """Extend an existing Flow video clip seamlessly with Veo 3.1 or Omni 1.2 Flash (3..10s)."""
    async def _do() -> list[dict[str, Any]]:
        async with state.make_client() as client:
            items = await client.extend_video(
                project,
                video_media_id,
                prompt,
                model=model,
                aspect_ratio=aspect,
                resolution=resolution,
                duration_seconds=duration,
                references=list(refs) if refs else None,
                max_credits=max_credits,
                wait=wait,
            )
            out_list = []
            for it in items:
                d = it.to_dict()
                if download and it.download_url:
                    saved = await client.download_media(it, output_path=output)
                    d["saved_path"] = str(saved)
                out_list.append(d)
            return out_list

    results = _run(_do())
    if state.as_json:
        _emit_json(results)
        return
    for r in results:
        console.print(f"[bold green]Extended Video:[/bold green] [cyan]{r['id']}[/cyan] ({r['status']})")
        if r.get("saved_path"):
            console.print(f"  Saved MP4: {r['saved_path']}")
        elif r.get("download_url"):
            console.print(f"  MP4 URL: {r['download_url']}")


@cli.command("edit")
@click.argument("video")
@click.argument("prompt")
@click.option("-P", "--project", default=None, help="Project ID (default: active project).")
@click.option("--model", default="omni", show_default=True, help="Model: omni (Omni 1.2 Flash) or raw edit model key.")
@click.option("--aspect", default=None, help="Aspect ratio: 16:9, 9:16, or 1:1 (default: preserve source).")
@click.option("--resolution", default="720p", show_default=True, help="Resolution: 720p or 360p.")
@click.option("--start-time", default=None, type=float, help="Optional clip start time in seconds.")
@click.option("--end-time", default=None, type=float, help="Optional clip end time in seconds (3..15s window).")
@click.option("--ref", "refs", multiple=True, help="Optional reference image media_id or path (up to 3).")
@click.option("-n", "--count", default=1, show_default=True, type=int, help="Number of edited outputs (1..4).")
@click.option("--seed", default=None, type=int, help="Optional RNG seed.")
@click.option("--max-credits", default=None, type=int, help="Abort before submit if estimated cost exceeds this budget (or set GFLOW_MAX_CREDITS).")
@click.option("--wait/--no-wait", default=True, show_default=True)
@click.option("-d", "--download", is_flag=True, help="Download edited MP4 locally.")
@click.option("-o", "--output", default=None)
@click.pass_obj
def cmd_edit(
    state: CliState,
    video: str,
    prompt: str,
    project: str | None,
    model: str,
    aspect: str | None,
    resolution: str,
    start_time: float | None,
    end_time: float | None,
    refs: tuple[str, ...],
    count: int,
    seed: int | None,
    max_credits: int | None,
    wait: bool,
    download: bool,
    output: str | None,
) -> None:
    """Conversationally edit an uploaded or generated 3-15s video clip (media_id or local video path)."""
    async def _do() -> list[dict[str, Any]]:
        async with state.make_client() as client:
            items = await client.edit_video(
                project,
                video,
                prompt,
                model=model,
                aspect_ratio=aspect,
                resolution=resolution,
                start_time_seconds=start_time,
                end_time_seconds=end_time,
                references=list(refs) if refs else None,
                count=count,
                seed=seed,
                max_credits=max_credits,
                wait=wait,
            )
            out_list = []
            for it in items:
                d = it.to_dict()
                if download and it.download_url:
                    saved = await client.download_media(it, output_path=output)
                    d["saved_path"] = str(saved)
                out_list.append(d)
            return out_list

    results = _run(_do())
    if state.as_json:
        _emit_json(results)
        return
    for r in results:
        console.print(f"[bold green]Edited Video:[/bold green] [cyan]{r['id']}[/cyan] ({r['status']})")
        if r.get("saved_path"):
            console.print(f"  Saved MP4: {r['saved_path']}")
        elif r.get("download_url"):
            console.print(f"  MP4 URL: {r['download_url']}")


@cli.command("upsample")
@click.argument("video_media_id")
@click.option("-P", "--project", default=None)
@click.option("--target", type=click.Choice(["1080p", "4k"]), default="1080p", show_default=True)
@click.option("--aspect", default="16:9", show_default=True)
@click.option("--max-credits", default=None, type=int, help="Abort before submit if estimated cost exceeds this budget (or set GFLOW_MAX_CREDITS).")
@click.option("--wait/--no-wait", default=True, show_default=True)
@click.option("-d", "--download", is_flag=True)
@click.option("-o", "--output", default=None)
@click.pass_obj
def cmd_upsample(
    state: CliState,
    video_media_id: str,
    project: str | None,
    target: str,
    aspect: str,
    max_credits: int | None,
    wait: bool,
    download: bool,
    output: str | None,
) -> None:
    """Upsample a Flow video clip to 1080p or 4K."""
    async def _do() -> list[dict[str, Any]]:
        async with state.make_client() as client:
            items = await client.upsample_video(
                project,
                video_media_id,
                target=target,
                aspect_ratio=aspect,
                max_credits=max_credits,
                wait=wait,
            )
            out_list = []
            for it in items:
                d = it.to_dict()
                if download and it.download_url:
                    saved = await client.download_media(it, output_path=output)
                    d["saved_path"] = str(saved)
                out_list.append(d)
            return out_list

    results = _run(_do())
    if state.as_json:
        _emit_json(results)
        return
    for r in results:
        console.print(f"[bold green]Upsampled Video ({target}):[/bold green] [cyan]{r['id']}[/cyan] ({r['status']})")


@cli.command("poll")
@click.argument("media_ids", nargs=-1, required=True)
@click.option("--wait/--no-wait", default=False, show_default=True, help="Keep polling until completed.")
@click.pass_obj
def cmd_poll(state: CliState, media_ids: tuple[str, ...], wait: bool) -> None:
    """Check or wait for asynchronous image/video generation status."""
    async def _do() -> list[dict[str, Any]]:
        async with state.make_client() as client:
            items = await client.poll_media(list(media_ids), wait=wait)
            return [it.to_dict() for it in items]

    results = _run(_do())
    if state.as_json:
        _emit_json(results)
        return
    for r in results:
        console.print(f"[cyan]{r['id']}[/cyan]: status=[bold]{r['status']}[/bold] type={r['media_type']} url={r['download_url'] or '-'}")


@cli.command("download")
@click.argument("media_id")
@click.option("-o", "--output", default=None, help="Output file or directory path.")
@click.pass_obj
def cmd_download(state: CliState, media_id: str, output: str | None) -> None:
    """Download a generated image or MP4 video by Media ID."""
    async def _do() -> Path:
        async with state.make_client() as client:
            return await client.download_media(media_id, output_path=output)

    saved = _run(_do())
    if state.as_json:
        _emit_json({"media_id": media_id, "saved_path": str(saved)})
    else:
        console.print(f"[bold green]Downloaded:[/bold green] {saved}")
