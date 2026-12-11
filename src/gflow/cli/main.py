"""`gflow` CLI — notebooklm-py-style command-line interface for Google Flow."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click
from rich.console import Console
from rich.table import Table

from .. import __version__
from ..auth import (
    doctor_check,
    find_notebooklm_storage_state,
    import_storage_state,
    login_via_browser,
)
from ..client import FlowClient
from ..exceptions import ERR_INTERNAL, EXIT_INTERNAL, GFlowError, ValidationError
from ..paths import (
    _atomic_write_json,
    get_active_profile,
    get_default_output_dir,
    list_profiles,
    load_context,
    save_context,
    set_active_profile,
)
from ..skill import (
    get_skill_markdown,
    install_mcp_config,
    install_skill,
    skill_status,
    uninstall_skill,
)

console = Console()
err_console = Console(stderr=True)


@dataclass
class CliState:
    profile: str | None
    storage: str | None
    as_json: bool
    headed: bool | None = None
    browser_engine: str | None = None

    def make_client(self) -> FlowClient:
        return FlowClient.from_storage(
            profile=self.profile,
            storage_path=self.storage,
            headless_recaptcha=(not self.headed) if self.headed is not None else None,
            browser_engine=self.browser_engine,
        )


def _emit_json(payload: Any) -> None:
    click.echo(json.dumps(payload, ensure_ascii=False, indent=2))


def _run(coro: Any) -> Any:
    ctx = click.get_current_context(silent=True)
    as_json = bool(getattr(getattr(ctx, "obj", None), "as_json", False))
    try:
        return asyncio.run(coro)
    except GFlowError as exc:
        if as_json:
            _emit_json(exc.to_error_payload())
        else:
            err_console.print(f"[bold red]Error:[/bold red] {exc}")
        sys.exit(exc.exit_code)
    except (click.ClickException, click.exceptions.Exit, click.Abort):
        raise
    except KeyboardInterrupt:
        err_console.print("[yellow]Interrupted.[/yellow]")
        sys.exit(130)
    except Exception as exc:  # noqa: BLE001 - last-resort guard so --json callers always get JSON
        debug = os.environ.get("GFLOW_DEBUG", "").strip() not in ("", "0", "false")
        if debug:
            err_console.print_exception()
        if as_json:
            _emit_json(
                {
                    "ok": False,
                    "error_code": ERR_INTERNAL,
                    "error": {
                        "code": ERR_INTERNAL,
                        "message": f"{type(exc).__name__}: {exc}",
                        "retriable": False,
                        "charged": "maybe",
                        "next_action": "none",
                    },
                }
            )
        elif not debug:
            err_console.print(
                f"[bold red]Unexpected error:[/bold red] {type(exc).__name__}: {exc}\n"
                "[dim]Set GFLOW_DEBUG=1 for a full traceback.[/dim]"
            )
        sys.exit(EXIT_INTERNAL)


def _subcmd_profile_cb(ctx: click.Context, _param: click.Parameter, value: str | None) -> None:
    if value is not None and isinstance(ctx.obj, CliState):
        ctx.obj.profile = value


def _subcmd_json_cb(ctx: click.Context, _param: click.Parameter, value: bool) -> None:
    if value and isinstance(ctx.obj, CliState):
        ctx.obj.as_json = True


def _subcmd_headed_cb(ctx: click.Context, _param: click.Parameter, value: bool | None) -> None:
    if value is not None and isinstance(ctx.obj, CliState):
        ctx.obj.headed = bool(value)


class _GFlowCommand(click.Command):
    """Click Command that also accepts global `-p/--profile` and `--json` after the subcommand."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        existing = {opt for p in self.params for opt in getattr(p, "opts", ())}
        if "--profile" not in existing and "-p" not in existing:
            self.params.append(
                click.Option(
                    ["-p", "--profile"],
                    default=None,
                    expose_value=False,
                    hidden=True,
                    callback=_subcmd_profile_cb,
                    help="Auth profile name (default: active or 'default').",
                )
            )
        if "--json" not in existing:
            self.params.append(
                click.Option(
                    ["--json"],
                    is_flag=True,
                    default=False,
                    expose_value=False,
                    hidden=True,
                    callback=_subcmd_json_cb,
                    help="Emit structured JSON output for agents/scripts.",
                )
            )
        if "--headed" not in existing:
            self.params.append(
                click.Option(
                    ["--headed/--headless"],
                    default=None,
                    expose_value=False,
                    hidden=True,
                    callback=_subcmd_headed_cb,
                    help="Run Flow browser in a visible window (default on desktop) or headless.",
                )
            )


class _GFlowGroup(click.Group):
    """Click Group that propagates global `-p/--profile` and `--json` acceptance to all subcommands."""

    command_class = _GFlowCommand
    group_class = type  # resolved below after class definition


_GFlowGroup.group_class = _GFlowGroup


@click.group(cls=_GFlowGroup, context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, prog_name="gflow")
@click.option("-p", "--profile", default=None, help="Auth profile name (default: active or 'default').")
@click.option("--storage", default=None, help="Explicit path to Playwright storage_state.json.")
@click.option("--json", "as_json", is_flag=True, help="Emit structured JSON output for agents/scripts.")
@click.option(
    "--headed/--headless",
    default=None,
    help="Run Flow browser in a visible window (default on desktop) or headless.",
)
@click.option(
    "--browser-engine",
    type=click.Choice(["playwright", "patchright"]),
    default=None,
    help="Browser automation engine for reCAPTCHA token minting (default: env GFLOW_BROWSER_ENGINE or playwright).",
)
@click.pass_context
def cli(
    ctx: click.Context,
    profile: str | None,
    storage: str | None,
    as_json: bool,
    headed: bool | None,
    browser_engine: str | None,
) -> None:
    """Google Flow CLI — AI video, image & Scene Builder studio for humans and agents."""
    ctx.obj = CliState(
        profile=profile,
        storage=storage,
        as_json=as_json,
        headed=headed,
        browser_engine=browser_engine,
    )


# ── Session & Auth Commands ──────────────────────────────────────────────────


@cli.command("login")
@click.option(
    "--browser",
    "browser_channel",
    type=click.Choice(["auto", "chrome", "chromium", "msedge"]),
    default="auto",
    show_default=True,
    help="Browser engine for Google sign-in ('auto' prefers system Chrome for Passkeys, falls back to Chromium).",
)
@click.option("--browser-timeout", default=300, show_default=True, help="Seconds to wait for login.")
@click.option("--fresh", is_flag=True, help="Start with a clean browser profile directory.")
@click.option(
    "--from-notebooklm",
    is_flag=True,
    help="Reuse existing Google session from ~/.notebooklm without opening a browser.",
)
@click.option(
    "--import-storage",
    default=None,
    type=click.Path(exists=True),
    help="Import an existing Playwright storage_state.json file.",
)
@click.pass_obj
def cmd_login(
    state: CliState,
    browser_channel: str,
    browser_timeout: int,
    fresh: bool,
    from_notebooklm: bool,
    import_storage: str | None,
) -> None:
    """Authenticate with Google Flow via browser or existing Google storage_state."""
    prof = get_active_profile(state.profile)
    if from_notebooklm or import_storage:
        src = Path(import_storage) if import_storage else find_notebooklm_storage_state()
        saved = import_storage_state(src, profile=prof)
    else:
        console.print(f"[cyan]Profile:[/cyan] {prof}")
        browser_desc = "Chrome (fallback: Chromium)" if browser_channel == "auto" else browser_channel
        console.print(f"Opening {browser_desc} for Google Flow login (up to {browser_timeout}s)...")
        saved = _run(
            login_via_browser(
                profile=prof,
                browser_channel=browser_channel,
                timeout_seconds=browser_timeout,
                fresh=fresh,
                storage_override=Path(state.storage) if state.storage else None,
            )
        )

    async def _verify() -> dict[str, Any]:
        async with FlowClient.from_storage(profile=prof, storage_path=saved) as client:
            acct = await client.whoami()
            credits = await client.get_credits()
            return {"account": acct.to_dict(), "credits": credits.to_dict(), "storage_path": str(saved)}

    info = _run(_verify())
    if state.as_json:
        _emit_json(info)
        return
    email = info["account"].get("email") or info["account"].get("user_id") or "authenticated"
    total_c = info["credits"]["total_credits"]
    console.print(f"[bold green]Authenticated![/bold green] Account: [bold]{email}[/bold] | Credits: [bold]{total_c}[/bold]")
    console.print(f"Saved credentials to: {saved}")


@cli.command("doctor")
@click.pass_obj
def cmd_doctor(state: CliState) -> None:
    """Diagnose local profile, cookies, Playwright browser, and live Flow connectivity."""
    report = doctor_check(state.profile, explicit_storage=state.storage)
    if report["cookies_valid"]:
        async def _live() -> dict[str, Any]:
            async with state.make_client() as client:
                acct = await client.whoami()
                cred = await client.get_credits()
                return {"live_auth_ok": True, "email": acct.email, "credits": cred.total_credits}

        try:
            report.update(asyncio.run(_live()))
        except Exception as exc:
            report["live_auth_ok"] = False
            report["live_error"] = str(exc)

    if state.as_json:
        _emit_json(report)
        return
    for k, v in report.items():
        console.print(f"[bold]{k}:[/bold] {v}")


@cli.command("status")
@click.pass_obj
def cmd_status(state: CliState) -> None:
    """Show current profile and active project context."""
    prof = get_active_profile(state.profile)
    ctx = load_context(prof)
    payload = {"profile": prof, **ctx}
    if state.as_json:
        _emit_json(payload)
        return
    console.print(f"[bold]Active Profile:[/bold] {prof}")
    if ctx.get("project_id"):
        console.print(f"[bold]Active Project:[/bold] {ctx.get('project_title', 'Untitled')} ({ctx['project_id']})")
    else:
        console.print("[dim]No active project set. Run 'gflow use <project_id>' or 'gflow list'.[/dim]")


@cli.command("use")
@click.argument("project_id")
@click.pass_obj
def cmd_use(state: CliState, project_id: str) -> None:
    """Set the active Google Flow project (accepts full UUID, prefix, or exact title)."""
    prof = get_active_profile(state.profile)

    async def _do() -> dict[str, Any]:
        async with state.make_client() as client:
            proj = await client.get_project(project_id)
            ctx = load_context(prof)
            ctx["project_id"] = proj.id
            ctx["project_title"] = proj.title
            save_context(ctx, prof)
            return proj.to_dict()

    proj_dict = _run(_do())
    if state.as_json:
        _emit_json(proj_dict)
        return
    console.print(f"[green]Active project set to:[/green] [bold]{proj_dict['title']}[/bold] ({proj_dict['id']})")


@cli.command("clear")
@click.pass_obj
def cmd_clear(state: CliState) -> None:
    """Clear the active project context."""
    prof = get_active_profile(state.profile)
    save_context({}, prof)
    if state.as_json:
        _emit_json({"cleared": True, "profile": prof})
    else:
        console.print("Cleared active project context.")


@cli.command("usage")
@click.pass_obj
def cmd_usage(state: CliState) -> None:
    """Show live Google Flow AI credits and subscription tier."""
    async def _do() -> dict[str, Any]:
        async with state.make_client() as client:
            cred = await client.get_credits()
            return cred.to_dict()

    data = _run(_do())
    if state.as_json:
        _emit_json(data)
        return
    table = Table(title="Google Flow AI Credits")
    table.add_column("Total Credits", justify="right", style="bold green")
    table.add_column("Subscription", justify="right")
    table.add_column("Top-up", justify="right")
    table.add_column("Service Tier", justify="center")
    table.add_column("Renews At (UTC)")
    table.add_row(
        str(data["total_credits"]),
        str(data["subscription_credits"]),
        str(data["topup_credits"]),
        str(data["service_tier"] or "-"),
        str(data["renews_at"] or "-"),
    )
    console.print(table)


@cli.command("models")
@click.option("--kind", type=click.Choice(["video", "image", "audio"]), default=None, help="Filter by model kind.")
@click.pass_obj
def cmd_models(state: CliState, kind: str | None) -> None:
    """List live video, image, and audio models available to your account."""
    async def _do() -> list[dict[str, Any]]:
        async with state.make_client() as client:
            items = await client.list_models(kind=kind)
            return [m.to_dict() for m in items]

    models = _run(_do())
    if state.as_json:
        _emit_json(models)
        return
    table = Table(title=f"Google Flow Models ({len(models)})")
    table.add_column("Kind", style="cyan")
    table.add_column("Family", style="bold")
    table.add_column("Model Key", style="green")
    table.add_column("Duration", justify="right")
    table.add_column("Credits", justify="right")
    table.add_column("Retires", style="yellow")
    for m in models:
        dur = f"{m['duration_seconds']}s" if m["duration_seconds"] else "-"
        costs = m.get("credits_by_tier") or {}
        if costs:
            unique_vals = sorted(set(costs.values()))
            credits_str = str(unique_vals[0]) if len(unique_vals) == 1 else "/".join(str(v) for v in unique_vals)
        else:
            credits_str = "-"
        retires = m.get("retirement_date") or "-"
        table.add_row(m["kind"], m["family_title"], m["key"], dur, credits_str, retires)
    console.print(table)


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
    prof = get_active_profile(state.profile)

    async def _do() -> dict[str, Any]:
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
        async with state.make_client() as client:
            pid = await client.resolve_project_id(project_id)
            await client.delete_project(pid)
            return pid

    deleted_id = _run(_do())
    if state.as_json:
        _emit_json({"deleted": True, "project_id": deleted_id})
    else:
        console.print(f"[yellow]Deleted project:[/yellow] {deleted_id}")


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
        async with state.make_client() as client:
            url, saved = await client.export_scene_mp4(project, scene_id, output_path=target_out)
            return {"scene_id": scene_id, "mp4_url": url, "saved_path": str(saved) if saved else None}

    data = _run(_do())
    if state.as_json:
        _emit_json(data)
        return
    console.print(f"[bold green]Exported Scene MP4![/bold green] Saved to: {data['saved_path']}")


# ── Single-Session Batch Pipeline Command ────────────────────────────────────


def _resolve_batch_var(value: Any, step_vars: dict[str, str], prev_id: str | None) -> Any:
    """Resolve ``$step_id``, ``${step_id}``, or ``$prev`` placeholders in batch step fields."""
    if isinstance(value, list):
        return [_resolve_batch_var(v, step_vars, prev_id) for v in value]
    if not isinstance(value, str) or not value.startswith("$"):
        return value
    token = value[2:-1].strip() if (value.startswith("${") and value.endswith("}")) else value[1:].strip()
    if token == "prev":
        if not prev_id:
            raise ValidationError("Batch step referenced '$prev' before any prior step produced an ID.")
        return prev_id
    if token not in step_vars:
        known = ", ".join(sorted(step_vars)) or "none"
        raise ValidationError(f"Unknown batch step variable {value!r} (defined step_ids: {known}).")
    return step_vars[token]


def _batch_file_sig(path_like: str | Path) -> str | None:
    p = Path(str(path_like)).expanduser()
    try:
        if not p.is_file():
            return None
        st = p.stat()
        return f"{p.resolve()}:{st.st_size}:{st.st_mtime_ns}"
    except OSError:
        return None


@cli.command("batch")
@click.argument("manifest_path")
@click.option(
    "-P",
    "--project",
    default=None,
    help="Project ID override (takes precedence over manifest 'project_id' and active project).",
)
@click.option(
    "--resume/--no-resume",
    default=False,
    show_default=True,
    help="Skip already-rendered output files and reuse cached step_id media IDs from sidecar state.",
)
@click.pass_obj
def cmd_batch(state: CliState, manifest_path: str, project: str | None, resume: bool) -> None:
    """Execute multiple uploads and chained generations sequentially in ONE warm browser session.

    Pass a JSON manifest file path (or '-' for stdin) containing ``{"steps": [...]}``.
    Steps can set ``"step_id": "kf1"`` and later steps can reference ``"$kf1"`` or ``"$prev"``
    in ``base_image``, ``start_frame``, ``end_frame``, ``refs``, or ``video_media_id``.
    Pass ``--resume`` (or ``"resume": true`` in manifest) for step-level idempotent resume.
    """
    prof = get_active_profile(state.profile)

    async def _do() -> dict[str, Any]:
        try:
            raw_text = (
                sys.stdin.read()
                if manifest_path.strip() == "-"
                else Path(manifest_path).expanduser().read_text(encoding="utf-8")
            )
            manifest = json.loads(raw_text)
        except (OSError, ValueError) as exc:
            raise ValidationError(f"Invalid batch manifest {manifest_path!r}: {exc}") from exc

        if not isinstance(manifest, dict) or not isinstance(manifest.get("steps"), list) or not manifest["steps"]:
            raise ValidationError("Batch manifest must be a JSON object with a non-empty 'steps' list.")

        steps: list[Any] = manifest["steps"]
        step_vars: dict[str, str] = {}
        step_results: list[dict[str, Any]] = []
        prev_id: str | None = None
        current_pid: str | None = project or manifest.get("project_id")
        active_ctx_pid: str | None = load_context(prof).get("project_id")

        manifest_resume = bool(manifest.get("resume", False))
        any_step_skip = any(isinstance(s, dict) and "skip_existing" in s for s in steps)
        persist_state = bool(resume or manifest_resume or manifest.get("state_file") or any_step_skip)

        sidecar_path: Path | None = None
        if persist_state:
            if manifest.get("state_file"):
                sidecar_path = Path(str(manifest["state_file"])).expanduser()
            elif manifest_path.strip() != "-":
                sidecar_path = Path(f"{Path(manifest_path).expanduser()}.state.json")

        state_doc: dict[str, Any] = {"scopes": {}}
        if sidecar_path is not None and sidecar_path.is_file():
            try:
                loaded_state = json.loads(sidecar_path.read_text(encoding="utf-8"))
                if isinstance(loaded_state, dict) and isinstance(loaded_state.get("scopes"), dict):
                    state_doc = loaded_state
            except (OSError, ValueError):
                pass

        def _scope_key_for(pid_val: str | None) -> str:
            effective = pid_val or active_ctx_pid or "_active_"
            return f"{prof}:{effective}"

        def _persist_step_state(scope_k: str, skey: str, record: dict[str, Any]) -> None:
            if sidecar_path is None:
                return
            scopes = state_doc.setdefault("scopes", {})
            bucket = scopes.setdefault(scope_k, {})
            bucket[skey] = record
            _atomic_write_json(sidecar_path, state_doc, mode=0o600)

        async with AsyncExitStack() as stack:
            lazy_client: FlowClient | None = None

            async def _get_client() -> FlowClient:
                nonlocal lazy_client
                if lazy_client is None:
                    lazy_client = await stack.enter_async_context(state.make_client())
                return lazy_client

            if manifest.get("create_project"):
                client = await _get_client()
                proj = await client.create_project(str(manifest["create_project"]))
                current_pid = proj.id
                if manifest.get("use_project"):
                    ctx = load_context(prof)
                    ctx["project_id"] = proj.id
                    ctx["project_title"] = proj.title
                    save_context(ctx, prof)

            for idx, step in enumerate(steps):
                if not isinstance(step, dict) or not isinstance(step.get("op"), str):
                    raise ValidationError(f"Batch step #{idx} must be an object with a string 'op' field.")
                op = step["op"].strip().lower().replace("-", "_")
                step_id = str(step["step_id"]).strip() if step.get("step_id") else None
                skey = step_id or f"step_{idx}"
                eff_pid = _resolve_batch_var(step.get("project_id"), step_vars, prev_id) or current_pid
                scope_k = _scope_key_for(str(eff_pid) if eff_pid else None)
                scope_bucket: dict[str, Any] = state_doc.get("scopes", {}).get(scope_k, {})
                should_try_skip = (
                    bool(step.get("skip_existing"))
                    if "skip_existing" in step
                    else bool(resume or manifest_resume)
                )

                try:
                    # 1. Resume check for generation/edit steps with an existing non-empty output file
                    if should_try_skip and op in (
                        "generate_image",
                        "generate_video",
                        "extend",
                        "extend_video",
                        "edit",
                        "edit_video",
                    ):
                        out_raw = step.get("output")
                        if isinstance(out_raw, str) and out_raw.strip():
                            out_file = Path(out_raw).expanduser()
                            if out_file.is_file() and out_file.stat().st_size > 0:
                                cached_rec = scope_bucket.get(skey)
                                cached_mid = (
                                    str(cached_rec["media_id"])
                                    if isinstance(cached_rec, dict) and cached_rec.get("media_id")
                                    else None
                                )
                                produced_id_skip = cached_mid or str(out_file)
                                entry_skip: dict[str, Any] = {
                                    "index": idx,
                                    "op": op,
                                    "step_id": step_id,
                                    "media_id": produced_id_skip,
                                    "saved_path": str(out_file),
                                    "skipped": True,
                                }
                                prev_id = produced_id_skip
                                if step_id:
                                    step_vars[step_id] = produced_id_skip
                                step_results.append(entry_skip)
                                continue

                    # 2. Resume check for upload steps with unchanged local source signature in same project scope
                    if should_try_skip and op in ("upload", "upload_image", "upload_video"):
                        if op in ("upload", "upload_image") and "paths" in step:
                            raw_paths = step["paths"]
                            src_sig = (
                                "|".join(sig or "?" for sig in (_batch_file_sig(x) for x in raw_paths))
                                if isinstance(raw_paths, list) and raw_paths
                                else None
                            )
                        else:
                            single_p = step.get("path") or step.get("file_path")
                            src_sig = _batch_file_sig(single_p) if single_p else None
                        cached_up = scope_bucket.get(skey)
                        if (
                            src_sig
                            and "?" not in src_sig
                            and isinstance(cached_up, dict)
                            and cached_up.get("op") == op
                            and cached_up.get("source_sig") == src_sig
                            and cached_up.get("media_id")
                        ):
                            produced_up = str(cached_up["media_id"])
                            entry_up: dict[str, Any] = {
                                "index": idx,
                                "op": op,
                                "step_id": step_id,
                                "media_id": produced_up,
                                "skipped": True,
                            }
                            if "items" in cached_up:
                                entry_up["items"] = cached_up["items"]
                            if "item" in cached_up:
                                entry_up["item"] = cached_up["item"]
                            prev_id = produced_up
                            if step_id:
                                step_vars[step_id] = produced_up
                            step_results.append(entry_up)
                            continue

                    client = await _get_client()

                    if op == "create_project":
                        proj = await client.create_project(str(step.get("title") or "Untitled project"))
                        current_pid = proj.id
                        if step.get("use"):
                            ctx = load_context(prof)
                            ctx["project_id"] = proj.id
                            ctx["project_title"] = proj.title
                            save_context(ctx, prof)
                        produced_id: str | None = proj.id
                        entry: dict[str, Any] = {"index": idx, "op": op, "step_id": step_id, "project": proj.to_dict()}
                    elif op in ("upload", "upload_image"):
                        if "paths" in step:
                            paths = step["paths"]
                            if not isinstance(paths, list) or not paths:
                                raise ValidationError(f"Step #{idx} ({op}): 'paths' must be a non-empty list.")
                            items = await client.upload_images(eff_pid, paths)
                            produced_id = items[0].id
                            serialized_items = [it.to_dict() for it in items]
                            entry = {
                                "index": idx,
                                "op": op,
                                "step_id": step_id,
                                "media_id": produced_id,
                                "items": serialized_items,
                            }
                            sig_multi = "|".join(sig or "?" for sig in (_batch_file_sig(x) for x in paths))
                            _persist_step_state(
                                scope_k,
                                skey,
                                {"op": op, "media_id": produced_id, "source_sig": sig_multi, "items": serialized_items},
                            )
                        else:
                            p = step.get("path") or step.get("file_path")
                            if not p:
                                raise ValidationError(f"Step #{idx} ({op}): missing 'path' or 'paths'.")
                            it = await client.upload_image(eff_pid, str(p))
                            produced_id = it.id
                            item_dict = it.to_dict()
                            entry = {"index": idx, "op": op, "step_id": step_id, "media_id": it.id, "item": item_dict}
                            _persist_step_state(
                                scope_k,
                                skey,
                                {"op": op, "media_id": it.id, "source_sig": _batch_file_sig(p), "item": item_dict},
                            )
                    elif op == "upload_video":
                        p = step.get("path") or step.get("file_path")
                        if not p:
                            raise ValidationError(f"Step #{idx} ({op}): missing 'path'.")
                        it = await client.upload_video(
                            eff_pid,
                            str(p),
                            trim_start_seconds=step.get("trim_start"),
                            trim_end_seconds=step.get("trim_end"),
                            wait=bool(step.get("wait", True)),
                        )
                        produced_id = it.id
                        item_dict = it.to_dict()
                        entry = {"index": idx, "op": op, "step_id": step_id, "media_id": it.id, "item": item_dict}
                        _persist_step_state(
                            scope_k,
                            skey,
                            {"op": op, "media_id": it.id, "source_sig": _batch_file_sig(p), "item": item_dict},
                        )
                    elif op == "generate_image":
                        refs_raw = step.get("refs", step.get("references"))
                        refs_resolved = _resolve_batch_var(refs_raw, step_vars, prev_id) if refs_raw else None
                        base_resolved = _resolve_batch_var(step.get("base_image"), step_vars, prev_id)
                        items = await client.generate_image(
                            eff_pid,
                            str(step.get("prompt") or ""),
                            model=str(step.get("model") or "3"),
                            aspect_ratio=str(step.get("aspect") or step.get("aspect_ratio") or "16:9"),
                            count=int(step.get("count", 1)),
                            references=refs_resolved,
                            base_image=base_resolved,
                            seed=step.get("seed"),
                            wait=bool(step.get("wait", True)),
                        )
                        out_items: list[dict[str, Any]] = []
                        for it in items:
                            d = it.to_dict()
                            if step.get("download") and it.download_url:
                                saved = await client.download_media(it, output_path=step.get("output"))
                                d["saved_path"] = str(saved)
                            out_items.append(d)
                        produced_id = items[0].id if items else None
                        entry = {"index": idx, "op": op, "step_id": step_id, "media_id": produced_id, "items": out_items}
                        if produced_id:
                            _persist_step_state(scope_k, skey, {"op": op, "media_id": produced_id, "output": step.get("output")})
                    elif op == "generate_video":
                        refs_raw = step.get("refs", step.get("references"))
                        refs_resolved = _resolve_batch_var(refs_raw, step_vars, prev_id) if refs_raw else None
                        sf = _resolve_batch_var(step.get("start_frame"), step_vars, prev_id)
                        ef = _resolve_batch_var(step.get("end_frame"), step_vars, prev_id)
                        items = await client.generate_video(
                            eff_pid,
                            str(step.get("prompt") or ""),
                            model=str(step.get("model") or "fast"),
                            aspect_ratio=str(step.get("aspect") or step.get("aspect_ratio") or "16:9"),
                            resolution=str(step.get("resolution") or "720p"),
                            duration_seconds=int(step.get("duration") or step.get("duration_seconds") or 8),
                            count=int(step.get("count", 1)),
                            start_frame=sf,
                            end_frame=ef,
                            references=refs_resolved,
                            scene_id=_resolve_batch_var(step.get("scene_id"), step_vars, prev_id),
                            seed=step.get("seed"),
                            wait=bool(step.get("wait", True)),
                        )
                        out_items = []
                        for it in items:
                            d = it.to_dict()
                            if step.get("download") and it.download_url:
                                saved = await client.download_media(it, output_path=step.get("output"))
                                d["saved_path"] = str(saved)
                            out_items.append(d)
                        produced_id = items[0].id if items else None
                        entry = {"index": idx, "op": op, "step_id": step_id, "media_id": produced_id, "items": out_items}
                        if produced_id:
                            _persist_step_state(scope_k, skey, {"op": op, "media_id": produced_id, "output": step.get("output")})
                    elif op == "frame_save":
                        vid_id = _resolve_batch_var(step.get("video_media_id"), step_vars, prev_id)
                        if not vid_id:
                            raise ValidationError(f"Step #{idx} (frame_save): missing 'video_media_id'.")
                        ts = float(step.get("at", step.get("timestamp", 0.0)))
                        it = await client.save_video_frame(eff_pid, str(vid_id), ts)
                        produced_id = it.id
                        entry = {"index": idx, "op": op, "step_id": step_id, "media_id": it.id, "item": it.to_dict()}
                        _persist_step_state(scope_k, skey, {"op": op, "media_id": it.id})
                    elif op in ("extend", "extend_video"):
                        vid_id = _resolve_batch_var(step.get("video_media_id"), step_vars, prev_id)
                        if not vid_id:
                            raise ValidationError(f"Step #{idx} ({op}): missing 'video_media_id'.")
                        refs_raw = step.get("refs", step.get("references"))
                        refs_resolved = _resolve_batch_var(refs_raw, step_vars, prev_id) if refs_raw else None
                        items = await client.extend_video(
                            eff_pid,
                            str(vid_id),
                            str(step.get("prompt") or ""),
                            model=str(step.get("model") or "fast"),
                            aspect_ratio=str(step.get("aspect") or step.get("aspect_ratio") or "16:9"),
                            resolution=str(step.get("resolution") or "720p"),
                            duration_seconds=int(step.get("duration") or step.get("duration_seconds") or 8),
                            references=refs_resolved,
                            wait=bool(step.get("wait", True)),
                        )
                        out_items = []
                        for it in items:
                            d = it.to_dict()
                            if step.get("download") and it.download_url:
                                saved = await client.download_media(it, output_path=step.get("output"))
                                d["saved_path"] = str(saved)
                            out_items.append(d)
                        produced_id = items[0].id if items else None
                        entry = {"index": idx, "op": op, "step_id": step_id, "media_id": produced_id, "items": out_items}
                        if produced_id:
                            _persist_step_state(scope_k, skey, {"op": op, "media_id": produced_id, "output": step.get("output")})
                    elif op in ("edit", "edit_video"):
                        vid_src = _resolve_batch_var(step.get("video") or step.get("video_media_id"), step_vars, prev_id)
                        if not vid_src:
                            raise ValidationError(f"Step #{idx} ({op}): missing 'video' or 'video_media_id'.")
                        refs_raw = step.get("refs", step.get("references"))
                        refs_resolved = _resolve_batch_var(refs_raw, step_vars, prev_id) if refs_raw else None
                        items = await client.edit_video(
                            eff_pid,
                            str(vid_src),
                            str(step.get("prompt") or ""),
                            model=str(step.get("model") or "omni"),
                            aspect_ratio=step.get("aspect") or step.get("aspect_ratio"),
                            resolution=str(step.get("resolution") or "720p"),
                            start_time_seconds=step.get("start_time_seconds"),
                            end_time_seconds=step.get("end_time_seconds"),
                            references=refs_resolved,
                            seed=step.get("seed"),
                            wait=bool(step.get("wait", True)),
                        )
                        out_items = []
                        for it in items:
                            d = it.to_dict()
                            if step.get("download") and it.download_url:
                                saved = await client.download_media(it, output_path=step.get("output"))
                                d["saved_path"] = str(saved)
                            out_items.append(d)
                        produced_id = items[0].id if items else None
                        entry = {"index": idx, "op": op, "step_id": step_id, "media_id": produced_id, "items": out_items}
                        if produced_id:
                            _persist_step_state(scope_k, skey, {"op": op, "media_id": produced_id, "output": step.get("output")})
                    else:
                        raise ValidationError(
                            f"Unsupported batch op {op!r} at step #{idx}. Supported: create_project, upload, "
                            "upload_video, generate_image, generate_video, frame_save, extend_video, edit_video."
                        )
                except GFlowError as exc:
                    exc.details = {
                        **exc.details,
                        "failed_step_index": idx,
                        "failed_step_id": step_id,
                        "step_ids": dict(step_vars),
                        "completed_steps": list(step_results),
                    }
                    raise

                if produced_id:
                    prev_id = produced_id
                    if step_id:
                        step_vars[step_id] = produced_id
                step_results.append(entry)

        return {
            "ok": True,
            "project_id": current_pid,
            "skipped_count": sum(1 for r in step_results if r.get("skipped")),
            "step_ids": step_vars,
            "results": step_results,
        }

    result = _run(_do())
    if state.as_json:
        _emit_json(result)
        return
    console.print(
        f"[bold green]Batch completed![/bold green] "
        f"({len(result['results'])} steps, {result['skipped_count']} skipped)"
    )
    for row in result["results"]:
        sid_label = f" [{row['step_id']}]" if row.get("step_id") else ""
        skip_label = " [dim](skipped)[/dim]" if row.get("skipped") else ""
        mid_label = f" -> [cyan]{row.get('media_id') or row.get('project', {}).get('id', '-')}[/cyan]"
        console.print(f"  #{row['index']} {row['op']}{sid_label}{mid_label}{skip_label}")


# ── Profile, Skill & MCP Installer Commands ──────────────────────────────────


@cli.group("profile")
def grp_profile() -> None:
    """Manage multiple Google Flow authentication profiles."""


@grp_profile.command("list")
@click.pass_obj
def cmd_profile_list(state: CliState) -> None:
    active = get_active_profile(state.profile)
    profs = list_profiles()
    if state.as_json:
        _emit_json({"active": active, "profiles": profs})
        return
    for p in profs or ["default"]:
        marker = "* " if p == active else "  "
        console.print(f"{marker}{p}")


@grp_profile.command("switch")
@click.argument("name")
@click.pass_obj
def cmd_profile_switch(state: CliState, name: str) -> None:
    set_active_profile(name)
    resolved = get_active_profile()
    if state.as_json:
        _emit_json({"ok": True, "active": resolved})
        return
    console.print(f"[green]Switched active profile to:[/green] {resolved}")


@cli.group("skill")
def grp_skill() -> None:
    """Install or manage the gflow Agent Skill for Antigravity, Claude Code, Codex, and Cursor."""


@grp_skill.command("install")
@click.option(
    "--target",
    type=click.Choice(["all", "antigravity", "claude", "codex", "cursor"]),
    default="all",
    show_default=True,
)
@click.pass_obj
def cmd_skill_install(state: CliState, target: str) -> None:
    installed = install_skill(target)
    if state.as_json:
        _emit_json(installed)
        return
    for k, path in installed.items():
        console.print(f"[green]Installed {k} skill:[/green] {path}")


@grp_skill.command("status")
@click.pass_obj
def cmd_skill_status(state: CliState) -> None:
    st = skill_status()
    if state.as_json:
        _emit_json(st)
        return
    for k, info in st.items():
        mark = "[green]installed[/green]" if info["installed"] else "[dim]not installed[/dim]"
        console.print(f"[bold]{k:12s}[/bold] {mark} ({info['path']})")


@grp_skill.command("show")
@click.pass_obj
def cmd_skill_show(state: CliState) -> None:
    md = get_skill_markdown()
    if state.as_json:
        _emit_json({"name": "gflow", "markdown": md})
        return
    click.echo(md)


@grp_skill.command("uninstall")
@click.option(
    "--target",
    type=click.Choice(["all", "antigravity", "claude", "codex", "cursor"]),
    default="all",
    show_default=True,
)
@click.pass_obj
def cmd_skill_uninstall(state: CliState, target: str) -> None:
    removed = uninstall_skill(target)
    if state.as_json:
        _emit_json(removed)
        return
    for k, ok in removed.items():
        if ok:
            console.print(f"[yellow]Removed {k} skill.[/yellow]")


@cli.group("mcp")
def grp_mcp() -> None:
    """Configure local stdio MCP integration for Antigravity, Claude Desktop, or Cursor."""


@grp_mcp.command("install")
@click.option(
    "--target",
    type=click.Choice(["antigravity", "claude-desktop", "cursor"]),
    default="antigravity",
    show_default=True,
)
@click.pass_obj
def cmd_mcp_install(state: CliState, target: str) -> None:
    cfg_path = install_mcp_config(target, profile=state.profile)
    if state.as_json:
        _emit_json({"target": target, "config_path": str(cfg_path)})
    else:
        console.print(f"[bold green]Registered gflow-mcp ({target}):[/bold green] {cfg_path}")
