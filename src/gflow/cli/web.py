"""Project-bound web commands shared by gflow web and gflow-web."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, NoReturn

import click

from .. import __version__
from .._batch import BatchStore
from .._batch_lock import exclusive
from .._extension_host import VERSION, control, request
from .._mcp_pause import check_profile
from .._web_batch import _valid_id, check_new_batch
from ..exceptions import GFlowError
from ..paths import (
    PROFILE_ENV,
    STORAGE_ENV,
    _atomic_write_json,
    get_active_profile,
    get_home_dir,
    validate_profile_name,
)
from ._common import CliState, _emit_json, cli
from .extension import extension, setup
from .web_quote import web_quote


def _stop(code: str) -> NoReturn:
    _emit_json(dict(ok=False, error_code=code, retriable=False))
    raise click.exceptions.Exit(2)


@cli.group("web", cls=click.Group)
@click.version_option(__version__, prog_name="gflow-py")
@click.pass_obj
def web(state: CliState) -> None:
    """Operate only the bound Chrome project. JSON output, no transport fallback."""
    state.as_json = True
    if (
        state.storage
        or state.headed is False
        or state.browser_engine
        or os.getenv(STORAGE_ENV)
    ):
        _stop("CHECK_LOCAL_ENVIRONMENT")


def _target() -> Path:
    return get_home_dir(create=False).resolve() / "web-target.json"


@web.command()
@click.argument("project")
@click.pass_obj
def bind(state: CliState, project: str) -> None:
    """Pin a project UUID locally, once per GFLOW_HOME. Does not enable generation."""
    target = _target()
    if not _valid_id(project):
        _stop("INVALID_PROJECT")
    try:
        data = dict(
            profile=get_active_profile(state.profile),
            project=project,
            home=str(target.parent),
        )
        with exclusive(target):
            if os.path.lexists(target):
                if target.is_symlink() or json.loads(target.read_text()) != data:
                    _stop("WEB_TARGET_ALREADY_BOUND")
            else:
                _atomic_write_json(target, data, durable=True)
    except (OSError, ValueError, GFlowError):
        _stop("CHECK_LOCAL_ENVIRONMENT")
    _emit_json(dict(bound=True, submitted=False))


def _binding(state: CliState) -> tuple[str, str]:
    target = _target()
    if target.is_symlink() or not target.is_file():
        _stop("WEB_TARGET_NOT_BOUND")
    data = json.loads(target.read_text())
    profile, project = validate_profile_name(data["profile"]), data["project"]
    if not _valid_id(project) or data["home"] != str(target.parent):
        _stop("CHECK_LOCAL_ENVIRONMENT")
    if (state.profile and state.profile != profile) or os.getenv(
        PROFILE_ENV, profile
    ) != profile:
        _stop("WRONG_CHROME_PROFILE")
    state.profile = profile
    return profile, project


def _doctor(profile: str, project: str) -> dict[str, Any]:
    state = setup(profile, "doctor")
    connected = state["connected"]
    matches = (
        connected
        and request(profile, expected_project=project)["project_matches"] is True
    )
    ready = bool(state["installed"] and matches and not state["paused_reason"])
    try:
        check_new_batch(BatchStore(profile, project, "check"))
        pending = False
    except GFlowError:
        pending = True
    return dict(
        version=VERSION,
        package_version=__version__,
        extension_version=VERSION,
        installed=state["installed"],
        connected=connected,
        target_matches=matches,
        paused_reason=state["paused_reason"],
        generation_opt_in=state["generation_opt_in"],
        pending_or_unreadable=pending,
        quote_ready=ready,
        provider_status="unknown",
        submit_configured=bool(ready and state["generation_opt_in"] and not pending),
    )


def _guard(profile: str, project: str, *, render: bool, resume: bool = False) -> None:
    check_profile(profile, render=render)
    status = _doctor(profile, project)
    if not status["connected"]:
        _stop("CONNECT_FLOW_QUOTE")
    if not status["target_matches"]:
        _stop("WRONG_CHROME_PROJECT")
    if not status["quote_ready"] or (render and not status["generation_opt_in"]):
        _stop("CHECK_PAUSE_OR_INSTALLATION")
    if status["pending_or_unreadable"] and not resume:
        _stop("CHECK_STATUS_BEFORE_GENERATING")


def _story(profile: str, project: str, name: str, args: dict[str, Any]) -> None:
    plan = args["plan"].resolve(strict=True)
    if json.loads(plan.read_text()).get("project_id") != project:
        _stop("WRONG_CHROME_PROJECT")
    args["plan"] = plan
    if (
        name == "story-produce"
        or args.get("prepare")
        or args.get("approval") is not None
    ):
        # The board checks ownership under lock before recovering an existing shot.
        _guard(profile, project, render=True, resume=name == "storyboard" and bool(args.get("approval")))


def _inspect(profile: str, project: str) -> None:
    check_profile(profile)
    status = _doctor(profile, project)
    if not status["connected"]:
        _stop("CONNECT_FLOW_QUOTE")
    if not status["target_matches"]:
        _stop("WRONG_CHROME_PROJECT")
    result = request(profile, inspect=True)
    if result["project"] != project or result["submitted"] is not False:
        _stop("WRONG_CHROME_PROJECT")
    return _emit_json(dict(assets=result["assets"], submitted=False))


def _dispatch(ctx: click.Context, name: str, args: dict[str, Any]) -> None:
    profile, project = _binding(ctx.obj)
    if name == "doctor":
        return _emit_json(_doctor(profile, project))
    if name == "story-ready":
        _guard(profile, project, render=True)
        return _emit_json(control(profile, project, "billing-check"))
    if name == "inspect":
        return _inspect(profile, project)
    if name == "quote":
        _guard(profile, project, render=False)
        return ctx.invoke(web_quote, project=project, extension=True, **args)
    if name.startswith("story"):
        _story(profile, project, name, args)
    else:
        args["project"] = project
    if name == "generate":
        _guard(profile, project, render=True)
        if args["credits"] != args["cap"]:
            _stop("SET_EXACT_APPROVED_CAP")
    return ctx.invoke(extension.commands[name], **args)


def _register(name: str, source: click.Command | None, help_text: str = "") -> None:
    # Reuse the real commands' validators and required confirmations. Do not
    # forward hidden root overrides or expose a project/transport selector.
    params = (
        [
            p
            for p in source.params
            if p.expose_value and p.name not in {"project", "extension"}
        ]
        if source
        else []
    )

    @click.pass_context
    def invoke(ctx: click.Context, **args: Any) -> None:
        try:
            _dispatch(ctx, name, args)
        except GFlowError as exc:
            _stop(exc.error_code)
        except (AttributeError, KeyError, TypeError, ValueError, OSError):
            _stop("CHECK_LOCAL_INSTALLATION")

    web.add_command(
        click.Command(
            name,
            params=params,
            callback=invoke,
            help=source.help if source else help_text,
        )
    )


_register("doctor", None, "Check the installed bridge and bound project locally.")
_register("inspect", None, "List visible images without revealing the project ID.")
_register(
    "story-ready",
    None,
    "Check readability of the selected activity tab without submitting.",
)
_register("quote", web_quote)
for _name in (
    "status",
    "generate",
    "storyboard",
    "story-status",
    "story-review",
    "story-export",
    "story-check",
    "story-produce",
):
    _register(_name, extension.commands[_name])
