"""Profile, Agent Skill and MCP installer commands."""

from __future__ import annotations


import click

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
