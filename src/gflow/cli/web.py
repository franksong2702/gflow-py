"""Project-bound web commands shared by gflow web and gflow-web."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

import click

from .. import __version__
from .._batch import BatchStore
from .._batch_lock import BUSY, exclusive
from .._extension_host import VERSION, control, request
from .._mcp_pause import check_profile
from .._web_batch import _valid_id, check_new_batch
from ..exceptions import GFlowError, RiskChallengedError, ValidationError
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


def _advice(exc: GFlowError) -> str:
    if isinstance(exc, RiskChallengedError):
        return "stop and tell the operator"
    if exc.details.get("cause") == BUSY:
        return "wait, then rerun the same command"
    if exc.charged == "maybe" and exc.details.get("resume", True):
        return "rerun the same command to resume, never a new key"
    if exc.charged == "no" and exc.next_action == "wait" and str(exc.details.get("cause")).startswith("PACING"):
        return "wait, then rerun the same command"
    return "stop and check Flow by hand"


def _emitted(state: CliState, work: Callable[[str, str], dict[str, Any]], *, charged: bool = False) -> None:
    try:
        _emit_json(work(*_binding(state)))
    except GFlowError as exc:
        _emit_json(dict(ok=False, error_code=exc.error_code, message=str(exc), retriable=False,
                        **({"charged": exc.charged, "next_action": _advice(exc)} if charged else {})))
        raise click.exceptions.Exit(2) from None
    except (AttributeError, KeyError, TypeError, ValueError, OSError):
        _stop("CHECK_LOCAL_INSTALLATION")


@web.command("upload")
@click.argument("file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--again", is_flag=True, help="Send once more after checking that the gallery lacks this image.")
@click.pass_obj
def upload(state: CliState, file: Path, again: bool) -> None:
    """Add one PNG to the bound project's gallery. No prompt, no credits.

    The gallery name comes from the file's hash, so repeating the same file
    returns the existing image instead of adding a second copy.
    """
    from .._web_upload import upload as run

    def work(profile: str, project: str) -> dict[str, Any]:
        _guard(profile, project, render=True)
        return run(profile, project, file, again=again)

    _emitted(state, work)


@web.command("results")
@click.pass_obj
def results(state: CliState) -> None:
    """List visible video cards. Read only."""

    def work(profile: str, project: str) -> dict[str, Any]:
        _guard(profile, project, render=True, resume=True)
        return dict(results=control(profile, project, "results")["results"], submitted=False)

    _emitted(state, work)


@web.command("budget")
@click.option("--set", "cap", type=click.IntRange(min=0), help="Operator only. Credits allowed per local day.")
@click.option("--add", type=click.IntRange(min=0), default=0, help="Record credits spent outside this tool today.")
@click.option("--operator-raise", "raise_cap", is_flag=True, help="Operator only. Agents must not raise the limit.")
@click.pass_obj
def budget(state: CliState, cap: int | None, add: int, raise_cap: bool) -> None:
    """Show or set the shared daily credit ceiling for extension submissions."""
    from .. import _daily_budget

    _emitted(state, lambda *_: _daily_budget.status() if cap is None and not add else _daily_budget.update(
        cap, add, raise_cap=raise_cap))


def _prompt() -> str:
    prompt = "" if sys.stdin.isatty() else sys.stdin.read(4097).removesuffix("\n")
    if not prompt.strip():
        raise ValidationError("Pipe the prompt on stdin.")
    return prompt


@web.command("fetch")
@click.option("--title", required=True, help="Exact card title from web results.")
@click.option("--media", "card", help="Media ID from web results, when several cards share the title.")
@click.option("--duration", type=click.IntRange(3, 15), required=True)
@click.option("--output", type=click.Path(path_type=Path), required=True)
@click.pass_obj
def fetch(state: CliState, title: str, card: str | None, duration: int, output: Path) -> None:
    """Save the 720p original of one finished card whose prompt matches stdin. No credits."""
    from .._web_shoot import fetch as run

    def work(profile: str, project: str) -> dict[str, Any]:
        prompt = _prompt()
        _guard(profile, project, render=True, resume=True)
        return run(profile, project, title, prompt, duration, output.expanduser().absolute(), card=card)

    _emitted(state, work)


@web.command("shoot")
@click.option("--key", required=True)
@click.option("--asset", "assets", multiple=True, required=True)
@click.option("--duration", type=click.IntRange(3, 15), required=True)
@click.option("--credits", type=click.IntRange(min=0), required=True, help="Exact approved price.")
@click.option("--output", type=click.Path(path_type=Path), required=True)
@click.option("--confirm", is_flag=True, required=True)
@click.pass_obj
def shoot(state: CliState, key: str, assets: tuple[str, ...], duration: int, credits: int,
          output: Path, confirm: bool) -> None:
    """Paid. Quote, submit once, wait and save one clip for review. Requires a daily limit."""
    from .. import _daily_budget
    from .._web_shoot import Shoot

    def work(profile: str, project: str) -> dict[str, Any]:
        prompt = _prompt()
        if not confirm or _daily_budget.status()["daily_cap"] is None:
            raise ValidationError("Set the daily limit with gflow web budget --set and confirm.")
        job = Shoot(profile, project, key, dict(assets=list(assets), duration=duration, credits=credits,
                                                prompt=prompt), output.expanduser().absolute())
        _guard(profile, project, render=True, resume=job.path.exists())
        return job.run()

    _emitted(state, work, charged=True)


@web.command("accept")
@click.option("--key", required=True)
@click.option("--sha256", required=True, help="Hash printed by web shoot.")
@click.option("--confirm-watched", is_flag=True, required=True, help="The clip was watched and matches this shot.")
@click.pass_obj
def accept(state: CliState, key: str, sha256: str, confirm_watched: bool) -> None:
    """Unlock the next shot after reviewing a saved clip. Local only, no credits."""
    from .._web_shoot import Shoot

    def work(profile: str, project: str) -> dict[str, Any]:
        if not confirm_watched:
            raise ValidationError("Watch the clip first.")
        return Shoot.saved_as(profile, project, key).accept(sha256)

    _emitted(state, work)


@web.command("production")
@click.argument(
    "action",
    type=click.Choice(
        [
            "status",
            "quote",
            "authorize",
            "run",
            "archive",
            "void",
            "approve",
            "retake",
            "select",
            "reconcile",
            "export",
        ]
    ),
)
@click.argument("plan", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--key", required=True)
@click.option(
    "--revision", type=click.IntRange(min=0), help="Latest production revision, required except status."
)
@click.option("--step", help="Explicit next step or review target.")
@click.option("--allow-upload", is_flag=True, help="Allow uploading approved PNGs during video quotes.")
@click.option("--tag-prompts", is_flag=True, help="Approve visible tracking suffixes for this quote.")
@click.option("--confirm", "approval", help="Approved stage digest. A run can spend credits.")
@click.option(
    "--max-credits", "cap", type=click.IntRange(min=0), help="Exact cumulative ceiling including retakes."
)
@click.option("--reviewer", type=click.Choice(["agent", "producer"]))
@click.option("--note", help="Record the review decision without private account data.")
@click.option("--take", type=click.IntRange(min=1), help="Previously archived frame version to select.")
@click.option("--prompt-file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--original", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--confirm-no-charge", is_flag=True, help="Producer verified no submission or debit.")
@click.option("--click-id")
@click.option("--media-id", "media")
@click.option(
    "--confirm-original", is_flag=True, help="Attest to the original file and receipt after review."
)
@click.option("--activity", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--output", type=click.Path(dir_okay=False, path_type=Path))
@click.pass_obj
def production(
    state: CliState,
    action: str,
    plan: Path,
    key: str,
    revision: int | None,
    prompt_file: Path | None,
    **args: Any,
) -> None:
    """Review-gated image and video production. Each run authorizes at most one click."""
    from .._production import execute

    try:
        profile, project = _binding(state)
        if action in ("quote", "run"):
            _guard(profile, project, render=True)
        if prompt_file:
            if action != "retake":
                _stop("RETAKE_ONLY")
            args["prompt"] = prompt_file.read_text(encoding="utf-8").strip()
        _emit_json(execute(profile, project, plan, key, action, revision, **args))
    except GFlowError as exc:
        _emit_json(
            dict(
                ok=False,
                error_code=exc.error_code,
                message=str(exc),
                retriable=False,
                next_action="stop",
                charged="maybe" if action == "run" else "unknown",
            )
        )
        raise click.exceptions.Exit(2) from None
    except (AttributeError, KeyError, TypeError, ValueError, OSError, IndexError, RecursionError):
        _stop("CHECK_PRODUCTION_STATE")
