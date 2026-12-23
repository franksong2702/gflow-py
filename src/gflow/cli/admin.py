"""Profile, Agent Skill and MCP installer commands."""

from __future__ import annotations


import click

from .._session_policy import auto_recover_enabled, keepalive_enabled
from .._stats import event, report
from .._mcp_pause import PAUSES, PauseStore, pause_state
from ..paths import (
    get_active_profile,
    list_profiles,
    set_active_profile,
)
from ..skill import (
    get_skill_markdown,
    install_mcp_config,
    install_skill,
    skill_status,
    uninstall_skill,
)


from ._common import CliState, _emit_json, cli, console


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
    """Manage MCP integrations and local operator recovery."""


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


@grp_mcp.command("status")
@click.pass_obj
def cmd_mcp_status(state: CliState) -> None:
    """Read the shared profile stop locally, without checking Google or starting a session."""
    profile = get_active_profile(state.profile)
    store = PauseStore(profile)
    reason, failed = pause_state(store)
    holder = None if failed else store.owner("risk") or store.owner("quota")
    wait = int(PauseStore(holder).cooldown_remaining("risk")) if holder else 0
    if state.as_json:
        _emit_json({"profile": profile, "paused_reason": reason, "pause_storage_error": failed,
                    "paused_by_profile": holder, "risk_cooldown_remaining_seconds": wait,
                    "cli_session_policy": {"keepalive": keepalive_enabled(), "auto_recover": auto_recover_enabled()},
                    "automatic_resume": False, "provider_status": "unknown"})
    else:
        label = "Local risk protection is on" if reason == "RISK_CHALLENGED" else reason or "No local pause"
        where = f" Paused by profile {holder}." if holder and holder != profile else ""
        click.echo(f"{profile}: {label}.{where} No automatic resume. Provider status unknown.")


@grp_mcp.command("resume")
@click.option("--reason", type=click.Choice(list(PAUSES)), required=True)
@click.option("--confirm", is_flag=True, required=True, help="Confirm the underlying issue is resolved.")
@click.option("--before-cooldown", is_flag=True,
              help="Operator only. Clear a risk pause less than 24 hours after the last risk signal.")
@click.pass_obj
def cmd_mcp_resume(state: CliState, reason: str, confirm: bool, before_cooldown: bool) -> None:
    """Clear only the specified profile pause after operator verification. No jobs are submitted."""
    profile = get_active_profile(state.profile)
    try:
        store = PauseStore(profile)
        cleared, wait = (store.clear(reason), 0.0) if before_cooldown else store.clear_if_cooled(reason)
        if wait > 0:
            raise click.ClickException(
                f"The risk signal is recent. Wait {wait / 3600:.1f} more hours. "
                "Agents must not override this. The operator can add --before-cooldown."
            )
        remaining = store.active()
        if cleared:
            event(profile, "resumed_" + reason)
    except OSError as exc:
        raise click.ClickException("Cannot access the profile's MCP pause markers.") from exc
    if state.as_json:
        _emit_json({"profile": profile, "reason": reason, "cleared": cleared, "remaining": remaining})
    else:
        outcome = "cleared" if cleared else "not present"
        click.echo(f"{profile} {reason} marker {outcome}. Remaining pause: {remaining or 'none'}.")


@cli.command("stats")
@click.option("--period", type=click.Choice(["day", "week"]), default="day", show_default=True)
@click.option("--offset", type=click.IntRange(0, 11), default=0, help="0 for current period, 1 for previous.")
@click.option("--diagnostic", is_flag=True, help="Only emit redacted local write diagnostics as JSON.")
@click.pass_obj
def cmd_stats(state: CliState, period: str, offset: int, diagnostic: bool) -> None:
    """Report local usage without opening a session or querying Flow."""
    data = report(get_active_profile(state.profile), period, offset, diagnostic=diagnostic)
    if state.as_json or diagnostic:
        _emit_json(data)
        return
    click.echo(f"{period} starting {data['start']} (local) — {data['status']}")
    if data.get("pending_writes") or data.get("dropped_writes"):
        click.echo(f"Local process writes pending: {data['pending_writes']}  Dropped: {data['dropped_writes']}")
    if "attempts" in data:
        click.echo(f"Attempts: {data['attempts']}  Outcomes: {data['outcomes']}  Models: {data['by_model']}")
        rate = data["completion_rate"]
        if rate is not None:
            click.echo(f"Completion: {rate:.1%} of {data['terminal_attempts']} terminal attempts (including rejections)")
        click.echo(f"Reasons: {data['reasons']}  Events: {data['events']}")
        for source in ("cli", "mcp"):
            click.echo(f"{source.upper()} batches: {data['workflows'][source]}")
        click.echo(data["workflows"]["note"])
        c = data["credits"]
        click.echo(f"Known estimates: {c['estimated_known']}  Unpriced: {c['unknown_estimates']}")
        for key in ("observed_net_decrease", "estimated_in_interval", "difference"):
            click.echo(f"{key}: {c[key] if c[key] is not None else 'unknown'}")
        click.echo(c["note"])
    for hint in data.get("advice", []):
        click.echo(hint)
