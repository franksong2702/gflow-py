"""Shared CLI plumbing: the root `cli` group, `CliState`, output and error handling."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from dataclasses import dataclass
from typing import Any

import click
from rich.console import Console

from .. import __version__
from .._mcp_pause import PAUSE_STATE_UNREADABLE, check_pause, check_profile, persist_risk
from ..paths import get_active_profile
from ..client import FlowClient
from ..exceptions import ERR_INTERNAL, EXIT_INTERNAL, GFlowError

console = Console()
err_console = Console(stderr=True)


@dataclass
class CliState:
    profile: str | None
    storage: str | None
    as_json: bool
    headed: bool | None = None
    browser_engine: str | None = None

    def check_write(self, *, render: bool) -> None:
        """Pin the checked profile before opening a session. Recheck each batch write."""
        try:
            self.profile = get_active_profile(self.profile)
            check_profile(self.profile, render=render)
        except OSError:
            check_pause(PAUSE_STATE_UNREADABLE, render=render, details={}, profile=self.profile)

    def make_client(self) -> FlowClient:
        self.profile = get_active_profile(self.profile)
        client = FlowClient.from_storage(
            profile=self.profile,
            storage_path=self.storage,
            headless_recaptcha=(not self.headed) if self.headed is not None else None,
            browser_engine=self.browser_engine,
        )
        client._stats_source = "cli"
        return client


def _emit_json(payload: Any) -> None:
    click.echo(json.dumps(payload, ensure_ascii=False, indent=2))


def _run(coro: Any) -> Any:
    ctx = click.get_current_context(silent=True)
    as_json = bool(getattr(getattr(ctx, "obj", None), "as_json", False))
    try:
        return asyncio.run(coro)
    except GFlowError as exc:
        persist_risk(getattr(getattr(ctx, "obj", None), "profile", None), exc)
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
                    help="Browser operations require a visible window. --headless is rejected.",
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
    help="Browser operations require a visible window. --headless is rejected.",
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
