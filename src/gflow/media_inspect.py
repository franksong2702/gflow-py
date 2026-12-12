"""Offline inspection of local Flow downloads using FFprobe and FFmpeg."""

from __future__ import annotations

import json
import math
import shutil
import stat
import struct
import subprocess
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .exceptions import ValidationError
from .media_probe import detect_video_mime

_THUMBNAIL_EDGE = 320
_MAX_PIXELS = 40_000_000
_MOV_EXTENSIONS = {".mp4", ".mov", ".m4v", ".3gp"}


@dataclass(frozen=True)
class _Media:
    kind: str
    mime_type: str
    demuxer: str


def _classify(header: bytes) -> _Media:
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return _Media("image", "image/png", "png_pipe")
    if header.startswith(b"\xff\xd8\xff"):
        return _Media("image", "image/jpeg", "jpeg_pipe")
    if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return _Media("image", "image/webp", "webp_pipe")

    video = detect_video_mime(header)
    if video is None:
        raise ValidationError("Expected a PNG, JPEG, WebP, MP4, MOV, M4V, 3GP, WebM or AVI file.")
    mime_type, extension = video
    demuxer = "mov" if extension in _MOV_EXTENSIONS else {".webm": "matroska", ".avi": "avi"}[extension]
    if demuxer == "matroska" and b"matroska" in header.lower():
        mime_type = "video/x-matroska"
    return _Media("video", mime_type, demuxer)


def _open_media(path: Path) -> tuple[Path, _Media, int]:
    try:
        path = path.resolve(strict=True)
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            raise ValidationError("Inspection requires a regular local file.")
        with path.open("rb") as source:
            media = _classify(source.read(64))
    except (OSError, RuntimeError) as exc:
        raise ValidationError("Cannot read the local media file.") from exc
    return path, media, info.st_size


def _tool(name: str) -> str:
    executable = shutil.which(name)
    if executable is None:
        raise ValidationError(f"Install FFmpeg and make {name} available on PATH.")
    return executable


def _run(args: list[str], phase: str) -> bytes:
    try:
        completed = subprocess.run(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=30, check=True,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValidationError(f"{phase} exceeded the 30-second inspection limit.") from exc
    except subprocess.CalledProcessError as exc:
        raise ValidationError(f"{phase} failed. The file may be corrupt or use an unsupported codec.") from exc
    except OSError as exc:
        raise ValidationError(f"Cannot run {phase}. Check the FFmpeg installation.") from exc
    return completed.stdout


def _input_args(path: Path, media: _Media) -> list[str]:
    # Force a known media demuxer so playlists and image sequences cannot be auto-selected.
    args = ["-max_alloc", "134217728", "-protocol_whitelist", "file", "-f", media.demuxer]
    if media.demuxer == "mov":
        args += ["-enable_drefs", "0"]
    return [*args, "-i", str(path)]


def _probe(executable: str, source: list[str]) -> dict[str, Any]:
    entries = "format=duration:stream=index,codec_type,width,height,duration:stream_disposition=attached_pic:stream_side_data=rotation"
    output = _run([executable, "-v", "error", *source, "-show_entries", entries, "-of", "json"], "Metadata probe")
    try:
        return json.loads(output)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValidationError("FFprobe returned invalid metadata.") from exc


def _duration(stream: dict[str, Any], metadata: dict[str, Any]) -> float | None:
    for value in (stream.get("duration"), metadata.get("format", {}).get("duration")):
        if value is None:
            continue
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(seconds) and seconds > 0:
            return seconds
    return None


def _dimensions(stream: dict[str, Any]) -> tuple[int, int]:
    width, height = stream.get("width", 0), stream.get("height", 0)
    if width <= 0 or height <= 0:
        raise ValidationError("The visual stream has no usable dimensions.")
    if width * height > _MAX_PIXELS:
        raise ValidationError("The visual stream exceeds the 40-megapixel inspection limit.")
    rotation = next((side["rotation"] for side in stream.get("side_data_list", []) if "rotation" in side), 0)
    return (height, width) if rotation % 180 == 90 else (width, height)


def _decode(args: list[str], has_audio: bool) -> int:
    audio_args = ["-map", "0:a"] if has_audio else []
    progress = _run(
        [*args, *audio_args, "-fps_mode", "passthrough", "-progress", "pipe:1", "-f", "null", "-"],
        "Media decode",
    )
    counts = [int(line[6:]) for line in progress.splitlines() if line.startswith(b"frame=")]
    if not counts or counts[-1] == 0:
        raise ValidationError("The file has no decodable visual frames.")
    return counts[-1]


@dataclass(frozen=True)
class _Frame:
    index: int
    width: int
    height: int
    pixels: bytes

    def is_black(self) -> bool:
        pixel_count = self.width * self.height
        near_black = sum(
            299 * r + 587 * g + 114 * b <= 16_000
            for r, g, b in zip(self.pixels[0::3], self.pixels[1::3], self.pixels[2::3])
        )
        return near_black >= 0.98 * pixel_count

    def difference(self, previous: _Frame) -> float:
        if (self.width, self.height) != (previous.width, previous.height):
            return math.inf
        return sum(abs(a - b) for a, b in zip(self.pixels, previous.pixels)) / len(self.pixels)

    def png(self) -> bytes:
        def chunk(kind: bytes, data: bytes) -> bytes:
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

        stride = self.width * 3
        rows = (b"\x00" + self.pixels[i : i + stride] for i in range(0, len(self.pixels), stride))
        return (
            b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", self.width, self.height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows)))
            + chunk(b"IEND", b"")
        )


def _sample(args: list[str], frame_count: int) -> list[_Frame]:
    indices = sorted({0, frame_count // 2, frame_count - 1})
    select = "+".join(f"eq(n,{index})" for index in indices)
    scale = f"scale={_THUMBNAIL_EDGE}:{_THUMBNAIL_EDGE}:force_original_aspect_ratio=decrease"
    output = _run(
        [*args, "-vf", f"select='{select}',{scale}", "-fps_mode", "passthrough",
         "-frames:v", str(len(indices)), "-c:v", "ppm", "-pix_fmt", "rgb24", "-f", "image2pipe", "pipe:1"],
        "Frame extraction",
    )
    return _parse_samples(output, indices)


def _parse_samples(output: bytes, indices: list[int]) -> list[_Frame]:
    frames: list[_Frame] = []
    for index in indices:
        magic, dimensions, depth, output = output.split(b"\n", 3)
        width, height = map(int, dimensions.split())
        if magic != b"P6" or depth != b"255" or not (0 < width <= _THUMBNAIL_EDGE and 0 < height <= _THUMBNAIL_EDGE):
            raise ValueError("Unexpected PPM frame header")
        size = width * height * 3
        pixels, output = output[:size], output[size:]
        if len(pixels) != size:
            raise ValueError("Incomplete PPM frame")
        frames.append(_Frame(index, width, height, pixels))
    if output:
        raise ValueError("Unexpected trailing frame data")
    return frames


def _save_samples(directory: Path, frames: list[_Frame]) -> list[str]:
    paths: list[str] = []
    try:
        directory.mkdir(parents=True, exist_ok=False)
        for frame in frames:
            path = directory / f"frame-{frame.index:06}.png"
            with path.open("xb") as handle:
                handle.write(frame.png())
            paths.append(str(path))
    except FileExistsError as exc:
        raise ValidationError("Choose a new directory for --frames-dir.") from exc
    except OSError as exc:
        raise ValidationError("Cannot write representative frames to --frames-dir.") from exc
    return paths


def inspect_media(path: Path, *, frames_dir: Path | None = None) -> dict[str, Any]:
    """Inspect the primary visual stream and any audio, with no Google Flow access."""
    path, media, size = _open_media(path)
    source = _input_args(path, media)
    ffprobe, ffmpeg = _tool("ffprobe"), _tool("ffmpeg")
    metadata = _probe(ffprobe, source)
    streams = metadata.get("streams", [])
    visual = next((s for s in streams if s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic")), None)
    if visual is None:
        raise ValidationError("The file has no visual stream.")
    width, height = _dimensions(visual)
    duration = _duration(visual, metadata) if media.kind == "video" else None
    has_audio = any(s["codec_type"] == "audio" for s in streams)
    args = [ffmpeg, "-v", "error", "-nostdin", "-xerror", "-err_detect", "explode",
            *source, "-map", f"0:{visual['index']}"]
    frame_count = _decode(args, has_audio)

    try:
        frames = _sample(args, frame_count)
    except ValueError as exc:
        raise ValidationError("FFmpeg returned incomplete or invalid representative frames.") from exc
    paths = _save_samples(frames_dir, frames) if frames_dir is not None else [None] * len(frames)
    black = [frame.is_black() for frame in frames]
    still = (
        all(frame.difference(previous) <= 2.0 for previous, frame in zip(frames, frames[1:]))
        if media.kind == "video" and len(frames) > 1 else None
    )
    flags = [flag for flag, present in (("black_sample", any(black)), ("still_samples", still)) if present]
    return {
        "ok": True,
        "path": str(path),
        "kind": media.kind,
        "mime_type": media.mime_type,
        "file_size_bytes": size,
        "decoded": True,
        "width": width,
        "height": height,
        "duration_seconds": duration,
        "has_audio": has_audio,
        "decoded_visual_frames": frame_count,
        "frames": [
            {"index": frame.index, "near_black": is_black, "saved_path": saved}
            for frame, is_black, saved in zip(frames, black, paths)
        ],
        "flags": flags,
    }
