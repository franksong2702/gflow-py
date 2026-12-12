"""Inspect downloaded media locally."""

from pathlib import Path

import click

from ..exceptions import ValidationError
from ..media_inspect import inspect_media
from ._common import CliState, _emit_json, cli


@cli.command("inspect")
@click.argument("path", type=click.Path(path_type=Path))
@click.option("--frames-dir", type=click.Path(path_type=Path), help="Write representative PNG frames to a new directory.")
@click.pass_obj
def cmd_inspect(state: CliState, path: Path, frames_dir: Path | None) -> None:
    """Check a local image or video download without accessing Google Flow."""
    try:
        report = inspect_media(path, frames_dir=frames_dir)
    except ValidationError as exc:
        if state.as_json:
            _emit_json(exc.to_error_payload())
        else:
            click.echo(f"Error: {exc}", err=True)
        raise click.exceptions.Exit(exc.exit_code) from exc

    if state.as_json:
        _emit_json(report)
        return
    click.echo(f"{report['mime_type']} · {report['width']}×{report['height']} · decoded")
    duration = report["duration_seconds"]
    if report["kind"] == "video":
        length = f"{duration:g} s" if duration is not None else "unknown duration"
        audio = "audio present" if report["has_audio"] else "no audio"
        click.echo(f"{length} · {audio} · {report['decoded_visual_frames']} frames")
    if report["flags"]:
        click.echo(f"Review: {', '.join(report['flags'])}")
    for frame in report["frames"]:
        if frame["saved_path"] is not None:
            click.echo(f"Frame {frame['index']}: {frame['saved_path']}")
