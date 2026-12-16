"""Offline portrait edit from checkpointed originals. No Flow transport."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile

from ._batch import Row
from ._batch_lock import exclusive
from ._story_handoff import _snapshot
from ._storyboard import Board, file_hash, parse, require
from ._web_batch import _verify
from .exceptions import ValidationError


def _run(argv: list[str]) -> bytes:
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, check=True, timeout=900).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValidationError("Local media processing failed. Check FFmpeg and the originals.") from exc


def _probe(path: Path, seconds: int) -> bool:
    _verify(path, seconds)
    streams = json.loads(_run(["ffprobe", "-v", "error", "-protocol_whitelist", "file",
                              "-f", "mov", "-show_streams", "-of", "json", str(path)]))["streams"]
    audio = [s for s in streams if s["codec_type"] == "audio"]
    require(len(audio) <= 1 and sum(s["codec_type"] == "video" for s in streams) == 1,
            "Expected one video and at most one audio track.")
    if audio:
        require(abs(float(audio[0]["duration"]) - seconds) < 0.1, "Incomplete audio.")
    return bool(audio)


def _encode(parts: list[tuple[Path, int]], out: Path) -> None:
    args = ["ffmpeg", "-nostdin", "-v", "error", "-xerror"]
    filters, labels = [], []
    for i, (path, seconds) in enumerate(parts):
        audio = _probe(path, seconds)
        args.extend(["-protocol_whitelist", "file", "-f", "mov", "-i", str(path)])
        filters.append(f"[{i}:v]setpts=PTS-STARTPTS,fps=24,trim=end_frame={seconds*24},setsar=1[v{i}]")
        src = f"[{i}:a]aresample=48000,aformat=channel_layouts=stereo,apad" if audio else "anullsrc=r=48000:cl=stereo"
        filters.append(f"{src},atrim=end_sample={seconds*48000},asetpts=PTS-STARTPTS[a{i}]")
        labels.append(f"[v{i}][a{i}]")
    filters.append("".join(labels)+f"concat=n={len(parts)}:v=1:a=1[v][a]")
    _run(args+["-filter_complex", ";".join(filters), "-map", "[v]", "-map", "[a]", "-map_metadata", "-1",
               "-c:v", "libx264", "-crf", "16", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
               "-movflags", "+faststart", "-n", str(out)])
    require(_probe(out, sum(length for _, length in parts)), "Missing final audio.")
    _run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(out), "-f", "null", "-"])


def assemble(parts: list[tuple[Path, int, str]], output: Path) -> Row:
    require(parts and output.suffix == ".mp4" and not os.path.lexists(output),
            "Use a new MP4 output. Existing files will not be overwritten.")
    require(len({h for _, _, h in parts}) == len(parts), "Duplicate original.")
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        movie = Path(tmp) / "final.mp4"
        for path, _, sha in parts:
            require(file_hash(path) == sha, "Original changed before export.")
        _encode([(p, sec) for p, sec, _ in parts], movie)
        for path, _, sha in parts:
            require(file_hash(path) == sha, "Original changed during export.")
        checksum = file_hash(movie)
        os.link(movie, output)
    return dict(status="exported", submitted=False, shots=len(parts), seconds=sum(p[1] for p in parts),
                sha256=checksum, originals=[p[2] for p in parts])


def export_story(profile: str, plan: Path, key: str, output: Path) -> Row:
    try:
        project, sources, videos = parse(plan)
        board = Board(profile, project, key, sources, videos)
        with exclusive(board.path), exclusive(board.path.parent / "web-profile"):
            board.load()
            snap = _snapshot(board, key)
            require(snap["state"] == "files_verified", "Unverified or paused storyboard.")
            parts = [(Path(v["output"]), v["duration"], line["sha256"])
                     for v, line in zip(videos, snap["shots"], strict=True)]
            return dict(assemble(parts, output.absolute()), billing=snap["billing"])
    except (OSError, TypeError, KeyError, ValueError, IndexError) as exc:
        raise ValidationError("Cannot verify originals or publish the edit. Stop.") from exc
