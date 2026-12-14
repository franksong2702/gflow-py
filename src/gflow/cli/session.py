"""Session, auth, account and model commands."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Literal

import click
from rich.markup import escape
from rich.table import Table

from ..auth import (
    doctor_check,
    find_notebooklm_storage_state,
    import_storage_state,
    login_via_browser,
)
from ..capabilities import capabilities, capabilities_with_client
from ..client import FlowClient
from .._mcp_pause import persist_risk
from ..exceptions import GFlowError
from ..paths import (
    get_active_profile,
    load_context,
    save_context,
)


from .._cmdcheck import check_gflow_command
from .._hostcheck import check_mcp_hosts
from ._common import CliState, _emit_json, _run, cli, console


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
    if state.headed is False:
        raise click.UsageError("Login requires a visible browser. Remove --headless.")

    async def _login() -> Path:
        state.check_write(render=False)
        if from_notebooklm or import_storage:
            src = Path(import_storage) if import_storage else find_notebooklm_storage_state()
            return import_storage_state(src, profile=prof)
        console.print(f"[cyan]Profile:[/cyan] {prof}")
        browser_desc = "Chrome (fallback: Chromium)" if browser_channel == "auto" else browser_channel
        console.print(f"Opening {browser_desc} for Google Flow login (up to {browser_timeout}s)...")
        return await login_via_browser(
            profile=prof,
            browser_channel=browser_channel,
            timeout_seconds=browser_timeout,
            fresh=fresh,
            storage_override=Path(state.storage) if state.storage else None,
        )

    async def _verify() -> dict[str, Any]:
        saved = await _login()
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
    console.print(f"Saved credentials to: {info['storage_path']}")


def _doctor_report(state: CliState, hosts: dict[str, Any]) -> dict[str, Any]:
    report = doctor_check(state.profile, explicit_storage=state.storage)
    report.update(check_gflow_command())
    if hosts["mcp_host_status"] != "not_configured":
        report.update(hosts)
    if report["cookies_valid"]:
        async def _live() -> dict[str, Any]:
            async with state.make_client() as client:
                acct = await client.whoami()
                cred = await client.get_credits()
                return {"live_auth_ok": True, "email": acct.email, "credits": cred.total_credits}

        try:
            report.update(asyncio.run(_live()))
        except Exception as exc:
            if isinstance(exc, GFlowError):
                persist_risk(state.profile, exc)
            report["live_auth_ok"] = False
            report["live_error"] = str(exc)

    return report


@cli.command("doctor")
@click.option("--mcp-hosts", is_flag=True, help="Only check proxy Host settings in this environment, offline.")
@click.pass_obj
def cmd_doctor(state: CliState, mcp_hosts: bool) -> None:
    """Diagnose profile, browser, Flow connectivity and configured MCP public hosts."""
    hosts = check_mcp_hosts()
    report = hosts if mcp_hosts else _doctor_report(state, hosts)
    if state.as_json:
        _emit_json(report)
    else:
        for k, v in report.items():
            console.print(f"[bold]{k}:[/bold] {escape(str(v))}")
    if mcp_hosts and hosts["mcp_host_status"] not in ("matched", "no_host_guard"):
        raise click.exceptions.Exit(2)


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


@cli.command("capabilities")
@click.option("--kind", type=click.Choice(["image", "video"]), default=None)
@click.option("--account", is_flag=True, help="Read the current model catalog once. Defaults to offline.")
@click.pass_obj
def cmd_capabilities(state: CliState, kind: Literal["image", "video"] | None, account: bool) -> None:
    """Compare documented modes and client support without generating media."""
    async def _online() -> dict[str, Any]:
        state.check_write(render=False)
        async with state.make_client() as client:
            return await capabilities_with_client(client, kind)

    report = _run(_online()) if account else capabilities(kind)
    if state.as_json:
        _emit_json(report)
        return
    table = Table("Kind", "Model", "Mode", "Client (seconds)", "Catalog")
    for row in report["capabilities"]:
        impl = row["implemented"]
        support = "yes" if impl["supported"] else "no"
        if "seconds" in impl:
            support = ", ".join(map(str, impl["seconds"]))
        table.add_row(row["kind"], row["model"], row["mode"], support, row["account"]["status"])
    console.print(table)
    click.echo(report["scope"])
    click.echo("No live render tested. Use --json for documented limits and per-duration availability.")


@cli.command("models")
@click.option("--kind", type=click.Choice(["video", "image", "audio"]), default=None, help="Filter by model kind.")
@click.pass_obj
def cmd_models(state: CliState, kind: str | None) -> None:
    """List live video, image, and audio models available to your account."""
    async def _do() -> list[dict[str, Any]]:
        state.check_write(render=False)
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
