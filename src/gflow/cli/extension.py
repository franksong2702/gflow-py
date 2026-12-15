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
from .._extension_host import HOST, ORIGIN, VERSION, paused_reason, request
from ..exceptions import GFlowError, ValidationError
from ..paths import _atomic_write_json, get_active_profile, get_home_dir, load_context
from ._common import CliState, _emit_json, _run, cli

FILES = ("manifest.json", "worker.js", "quote.js", "original.js")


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


def _layout(profile: str) -> tuple[Path, dict, str]:
    home = get_home_dir().resolve()
    if len(os.fsencode(home / "quote.sock")) >= 104:
        raise ValidationError("GFLOW_HOME is too long for the local extension socket.")
    base = home / "chrome-quote"
    host = base / "host"
    spec = dict(name=HOST, path=str(host), type="stdio", description="gflow-py quotes",
                allowed_origins=[ORIGIN])
    script = ("#!/bin/sh\n# gflow-py quote host\nexport GFLOW_HOME=" + shlex.quote(str(home))
              + "\nexec " + shlex.join([sys.executable, "-I", "-m", "gflow._extension_host", profile])
              + ' "$@"\n')
    return base, spec, script


def _write(path: Path, body: bytes, mode: int) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(body)
    tmp = Path(f.name)
    try:
        tmp.chmod(mode)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def setup(profile: str, action: str) -> dict:
    registration = _registration()
    base, spec, script = _layout(profile)
    folder = base / "extension"
    source = _source()
    if action == "doctor":
        matches = (registration.is_file() and json.loads(registration.read_text()) == spec
                   and (base / "host").is_file() and (base / "host").read_text() == script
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
        return dict(installed=matches, connected=connected, version=VERSION, directory=str(folder),
                    project_matches=project_matches, paused_reason=reason, provider_status="unknown",
                    quote_enabled=connected and reason is None and project_matches is not False, diagnostic=diagnostic)
    with exclusive(base):
        if registration.is_symlink() or base.is_symlink() or folder.is_symlink():
            raise ValidationError("Refusing a linked extension destination.")
        if action == "install" and (registration.exists() or base.exists()):
            raise ValidationError("Existing extension setup. Check extension doctor before upgrade.")
        if action == "upgrade":
            if (not registration.is_file() or json.loads(registration.read_text()) != spec
                    or not (base / "host").is_file() or not (base / "host").read_text().endswith(
                        f' gflow._extension_host {profile} "$@"\n')):
                raise ValidationError("Use the original profile and installation directory.")
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        for name in FILES:
            _write(folder / name, (source / name).read_bytes(), 0o600)
        _write(base / "host", script.encode(), 0o700)
        _atomic_write_json(registration, spec)
    return dict(installed=True, directory=str(folder), version=VERSION,
                next="Load unpacked in chrome://extensions" if action == "install" else "Reload in chrome://extensions")


@cli.group("extension")
def extension() -> None:
    """Manage the optional local Chrome quote bridge."""


async def _execute(state: CliState, action: str) -> dict:
    try:
        if action == "inspect":
            state.check_write(render=False)
            return request(get_active_profile(state.profile), inspect=True)
        return setup(get_active_profile(state.profile), action)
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
_command("upgrade", "Refresh the registered host and bundled files, then reload in Chrome.")
_command("doctor", "Check installation and the live connection. Does not launch Chrome.")

_command("inspect", "List the clicked project ID and up to 16 unique visible image names without clicking.")
