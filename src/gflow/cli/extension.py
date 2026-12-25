"""Explicit, user-scoped Chrome extension setup. No browser launch."""
from __future__ import annotations

import json
import os
import shlex
import sys
import tempfile
from pathlib import Path

import click

from .._batch_lock import exclusive
from .._extension_host import HOST, ORIGIN, VERSION, address, generate, paused_reason, request
from ..exceptions import GFlowError, ValidationError
from ..paths import STORAGE_ENV, _atomic_write_json, get_active_profile, get_home_dir, load_context
from ._common import CliState, _emit_json, _run, cli

FILES = ("manifest.json", "worker.js", "activity.js", "quote.js", "original.js", "story.js", "editor.js")


def _source() -> Path:
    source = Path(__file__).resolve().parents[1] / "_extension_files"
    return source if source.is_dir() else Path(__file__).resolve().parents[3] / "extension"


def _registration() -> Path:
    if sys.platform == "darwin":
        root = Path.home() / "Library/Application Support/Google/Chrome"
    elif sys.platform.startswith("linux"):
        root = Path.home() / ".config/google-chrome"
    else:
        raise ValidationError("The experimental extension requires Chrome on macOS or Linux.")
    return root / "NativeMessagingHosts" / (HOST + ".json")


def _layout(profile: str) -> tuple[Path, dict, str, str]:
    home = get_home_dir().resolve()
    if len(os.fsencode(home / "quote.sock")) >= 104:
        raise ValidationError("GFLOW_HOME is too long for the local extension socket.")
    base = home / "chrome-quote"
    host = base / "host"
    spec = dict(name=HOST, path=str(host), type="stdio", description="gflow-py quotes",
                allowed_origins=[ORIGIN])

    def launcher(enabled: bool) -> str:
        command = shlex.join([sys.executable, "-I", "-m", "gflow._extension_host", profile])
        return ("#!/bin/sh\n# gflow-py quote host\nexport GFLOW_HOME=" + shlex.quote(str(home))
                + f'\nexport GFLOW_EXTENSION_GENERATE={int(enabled)}\nexec {command} "$@"\n')

    return base, spec, launcher(False), launcher(True)


def _write(path: Path, body: bytes, mode: int) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(body)
    tmp = Path(f.name)
    try:
        tmp.chmod(mode)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _doctor(profile: str, registration: Path, spec: dict, base: Path, script: str, enabled: str) -> dict:
    source = _source()
    folder = base / "extension"
    matches = (registration.is_file() and json.loads(registration.read_text()) == spec
               and (base / "host").is_file() and (base / "host").read_text() in (script, enabled)
               and os.access(base / "host", os.X_OK)
               and all((folder / f).is_file() and (folder / f).read_bytes() == (source / f).read_bytes()
                       for f in FILES))
    connected = False
    project_matches = None
    diagnostic = "Check the registered profile, launcher and installed extension files."
    if matches:
        try:
            expected = load_context(profile).get("project_id")
            status = request(profile, expected_project=expected)
            connected = bool(status.get("connected"))
            project_matches = status.get("project_matches")
            diagnostic = "Connected"
            if project_matches is False:
                diagnostic = "Connected to another project. Open the target project before resuming."
        except GFlowError as exc:
            diagnostic = str(exc)
    reason = paused_reason(profile)
    return dict(generation_opt_in=matches and (base / "host").read_text() == enabled, installed=matches,
                connected=connected, version=VERSION, directory=str(folder),
                project_matches=project_matches, paused_reason=reason, provider_status="unknown",
                quote_enabled=connected and reason is None and project_matches is not False, diagnostic=diagnostic)


def setup(profile: str, action: str, *, allow_generation: bool = False) -> dict:
    registration = _registration()
    base, spec, script, enabled = _layout(profile)
    folder = base / "extension"
    source = _source()
    if action == "doctor":
        return _doctor(profile, registration, spec, base, script, enabled)
    if allow_generation and action != "upgrade":
        raise ValidationError("Opt in with upgrade only.")
    busy = "The extension is connected or being set up. Disconnect it in Chrome, then try again."
    with exclusive(base, message=busy), exclusive(address(), message=busy):
        if registration.is_symlink() or base.is_symlink() or folder.is_symlink():
            raise ValidationError("Refusing a linked extension destination.")
        if action == "install" and (registration.exists() or base.exists()):
            raise ValidationError("Existing extension setup. Check extension doctor before upgrade.")
        if action == "upgrade":
            if (not registration.is_file() or json.loads(registration.read_text()) != spec
                    or not (base / "host").is_file() or not (base / "host").read_text().endswith(
                        f' gflow._extension_host {profile} "$@"\n')):
                raise ValidationError("Use the original profile and installation directory.")
        if allow_generation:
            script = enabled
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        for name in FILES:
            _write(folder / name, (source / name).read_bytes(), 0o600)
        _write(base / "host", script.encode(), 0o700)
        _atomic_write_json(registration, spec)
    return dict(generation_opt_in=script == enabled, installed=True, directory=str(folder), version=VERSION,
                next="Load unpacked in chrome://extensions" if action == "install" else "Reload in chrome://extensions")


@cli.group("extension")
def extension() -> None:
    """Manage the optional local Chrome quote bridge."""


async def _execute(state: CliState, action: str, *, allow_generation: bool = False) -> dict:
    try:
        if action == "inspect":
            state.check_write(render=False)
            return request(get_active_profile(state.profile), inspect=True)
        return setup(get_active_profile(state.profile), action, allow_generation=allow_generation)
    except (OSError, ValueError):
        raise ValidationError("Cannot verify extension files. Check installation and permissions.") from None


def _command(action: str, help_text: str) -> None:
    @extension.command(action, help=help_text)
    @click.pass_obj
    def execute(state: CliState) -> None:
        result = _run(_execute(state, action))
        if state.as_json:
            _emit_json(result)
        else:
            for k, v in result.items():
                if k == "paused_reason" and v == "RISK_CHALLENGED":
                    click.echo("Local protection is on. Google status has not been checked.")
                else:
                    click.echo(f"{k}: {v}")


_command("install", "Copy the bundled extension and register the native host for this profile.")

_command("doctor", "Check installation and the live connection. Does not launch Chrome.")

_command("inspect", "List the clicked project ID and up to 16 unique visible image names without clicking.")


@extension.command("upgrade")
@click.option("--allow-generation", is_flag=True, help="Trust local processes to request paid clicks until next upgrade.")
@click.pass_obj
def upgrade(state: CliState, allow_generation: bool) -> None:
    """Disconnect first. Plain upgrade disables generation. Reload the extension afterwards."""
    _emit_json(_run(_execute(state, "upgrade", allow_generation=allow_generation)))


@extension.command("generate")
@click.argument("project")
@click.option("--key", required=True)
@click.option("--asset", multiple=True, required=True)
@click.option("--duration", type=int)
@click.option("--quote-id", required=True, help="One-use ID from this connection’s web quote.")
@click.option("--expected-credits", "credits", type=int, required=True)
@click.option("--max-credits", "cap", type=int, required=True)
@click.option("--confirm", is_flag=True, required=True)
@click.pass_obj
def generate_once(state: CliState, project: str, asset: tuple[str, ...], **options) -> None:
    """Request one paid click. Read the prompt from stdin. Never retry an uncertain shot."""
    async def execute() -> dict:
        state.check_write(render=True)
        stream = sys.stdin
        if state.storage or os.environ.get(STORAGE_ENV) or state.headed is False or sys.stdin.isatty():
            raise ValidationError("Use normal Chrome, the registered profile and piped stdin.")
        return generate(get_active_profile(state.profile), project, assets=list(asset),
                        prompt=stream.read(4097).removesuffix("\n"), **options)
    _emit_json(_run(execute()))


@extension.command("status")
@click.argument("project")
@click.option("--key", required=True)
@click.pass_obj
def shot_status(state: CliState, project: str, key: str) -> None:
    """Inspect a local generation attempt even when paused or disconnected."""
    from .._batch import BatchStore

    async def execute() -> dict:
        record = BatchStore(get_active_profile(state.profile), project, key).status()
        row = record["steps"][0]
        if row.get("transport") != "extension":
            raise ValidationError("Not an extension shot.")
        return dict(status=record["status"], phase=row["phase"], revision=record["revision"],
                    click_id=row["click_id"], click_reported=row.get("click_reported", False),
                    **({"candidate": row["candidate"]} if row.get("candidate") else {}),
                    stopped_before_click=row.get("stopped_before_click", False),
                    estimated_committed=record["budget"]["estimated_committed"], retriable=False)
    _emit_json(_run(execute()))


@extension.command("storyboard")
@click.argument("plan", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--key", required=True)
@click.option("--tag-prompts", "tagged", is_flag=True, help="Append visible random shot IDs for automatic matching.")
@click.option("--retry-files", is_flag=True, help="Re-request missing file transfers, never repeat a paid click.")
@click.option("--prepare", is_flag=True, help="Upload PNG inputs and collect web prices without submitting.")
@click.option("--confirm", "approval", help="Approval digest from --prepare. Enables paid submission.")
@click.option("--max-credits", "cap", type=click.IntRange(min=0))
@click.option("--activity", type=click.Path(exists=True, dir_okay=False, path_type=Path),
              help="Independent activity observations for all previously verified shots.")
@click.pass_obj
def storyboard(state: CliState, plan: Path, key: str, prepare: bool, approval: str | None, cap: int | None,
               tagged: bool, retry_files: bool, activity: Path | None) -> None:
    """Validate locally by default. Advance at most one approved shot."""
    from .._storyboard import execute

    async def run() -> dict:
        if prepare or approval is not None:
            state.check_write(render=True)
            if state.storage or os.environ.get(STORAGE_ENV) or state.headed is False:
                raise ValidationError("Use the registered Chrome profile.")
        return execute(get_active_profile(state.profile), plan, key, prepare=prepare, approval=approval, cap=cap,
                       tagged=tagged, retry_files=retry_files, activity=activity)
    _emit_json(_run(run()))


@extension.command("story-review")
@click.argument("plan", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--key", required=True)
@click.option("--shot", type=click.IntRange(min=1), required=True)
@click.option("--click-id", required=True)
@click.option("--media-id", required=True)
@click.option("--original", type=click.Path(exists=True, dir_okay=False, path_type=Path), required=True)
@click.option("--confirm-reviewed", is_flag=True, required=True)
@click.pass_obj
def review_story(state: CliState, plan: Path, key: str, shot: int, click_id: str, media_id: str,
                 original: Path, confirm_reviewed: bool) -> None:
    """Record a human-verified original for one attempt. Local only, no submission."""
    from .._storyboard import Board, adopt, parse

    async def run() -> dict:
        if not confirm_reviewed:
            raise ValidationError("Review required.")
        try:
            project, sources, videos = parse(plan)
            board = Board(get_active_profile(state.profile), project, key, sources, videos)
            with exclusive(board.path):
                board.load()
                return adopt(board, shot, click_id, media_id, original)
        except (OSError, TypeError, KeyError, ValueError) as exc:
            raise ValidationError("Check storyboard, original and checkpoint.") from exc
    _emit_json(_run(run()))


@extension.command("story-status")
@click.argument("plan", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--key", required=True)
@click.pass_obj
def story_status(state: CliState, plan: Path, key: str) -> None:
    """Read local reservations and verified outputs without connecting to Chrome."""
    from .._story_handoff import handoff

    async def run() -> dict:
        return handoff(get_active_profile(state.profile), plan, key)
    _emit_json(_run(run()))


@extension.command("story-export")
@click.argument("plan", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--key", required=True)
@click.option("--output", type=click.Path(dir_okay=False, path_type=Path), required=True)
@click.pass_obj
def story_export(state: CliState, plan: Path, key: str, output: Path) -> None:
    """Assemble verified originals locally, retaining order and audio."""
    from .._story_export import export_story

    async def run() -> dict:
        return export_story(get_active_profile(state.profile), plan, key, output)
    _emit_json(_run(run()))


@extension.command("story-check")
@click.argument("plan", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--key", required=True)
@click.option("--activity", type=click.Path(exists=True, dir_okay=False, path_type=Path), required=True)
@click.pass_obj
def story_check(state: CliState, plan: Path, key: str, activity: Path) -> None:
    """Match local activity evidence. Never submit or contact Google."""
    from .._story_handoff import check_activity

    async def run() -> dict:
        return check_activity(get_active_profile(state.profile), plan, key, activity)
    _emit_json(_run(run()))


@extension.command("story-produce")
@click.argument("plan", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--key", required=True)
@click.option("--output", type=click.Path(dir_okay=False, path_type=Path), required=True)
@click.option("--confirm", required=True, help="Approved storyboard digest. May spend credits.")
@click.option("--max-credits", type=click.IntRange(min=1), required=True)
@click.option("--approve-all", is_flag=True, required=True, help="Explicitly authorize the entire priced board.")
@click.pass_obj
def story_produce(state: CliState, plan: Path, key: str, output: Path, confirm: str,
                  max_credits: int, approve_all: bool) -> None:
    """Paid. Stop at the first unknown charge, receipt, file, price or account state."""
    from .._story_produce import produce

    async def run() -> dict:
        state.check_write(render=True)
        if not approve_all or state.storage or os.environ.get(STORAGE_ENV) or state.headed is False:
            raise ValidationError("Use the approved Chrome profile and explicit board approval.")
        return produce(get_active_profile(state.profile), plan, key, confirm, max_credits, output)
    _emit_json(_run(run()))
