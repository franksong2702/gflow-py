"""Offline inspection tests using generated media, never a Flow client."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from gflow.cli.main import cli


@pytest.fixture
def ffmpeg() -> str:
    executable = shutil.which("ffmpeg")
    if not executable or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and FFprobe are needed to generate and inspect synthetic media")
    return executable


def _make_media(ffmpeg: str, path: Path, *args: str) -> None:
    subprocess.run(
        [ffmpeg, "-v", "error", "-f", "lavfi", *args, str(path)],
        timeout=15, check=True, stdin=subprocess.DEVNULL,
    )


def _inspect(path: Path | str, *args: str) -> tuple[int, dict]:
    result = CliRunner().invoke(cli, ["inspect", str(path), "--json", *args])
    assert result.output, result.exception
    return result.exit_code, json.loads(result.output)


def test_video_decode_audio_and_representative_frames(ffmpeg: str, tmp_path: Path, monkeypatch) -> None:
    def forbid_flow_client(*args, **kwargs):
        pytest.fail("Offline inspection must never open a Flow client")

    monkeypatch.setattr("gflow.cli._common.CliState.make_client", forbid_flow_client)
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "unused-home"))
    clip = tmp_path / "moving.mp4"
    _make_media(
        ffmpeg, clip, "-i", "testsrc2=size=80x64:rate=8:duration=1",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=8000:duration=1",
        "-c:v", "mpeg4", "-c:a", "aac", "-movflags", "+faststart",
    )
    # The detector uses file content, not the name or suffix.
    renamed = clip.rename(tmp_path / "-clip [test].jpg")
    previews = tmp_path / "review frames"
    code, report = _inspect(renamed, "--frames-dir", str(previews))
    assert code == 0, report
    assert report["ok"] and report["decoded"] and report["has_audio"]
    assert report["kind"] == "video"
    assert report["mime_type"] == "video/mp4"
    assert (report["width"], report["height"]) == (80, 64)
    assert report["duration_seconds"] == pytest.approx(1.0, abs=0.05)
    assert report["decoded_visual_frames"] == 8
    assert report["flags"] == []
    assert [frame["index"] for frame in report["frames"]] == [0, 4, 7]
    assert len({path.read_bytes() for path in previews.iterdir()}) == 3
    for frame in report["frames"]:
        frame_code, image = _inspect(frame["saved_path"])
        assert frame_code == 0, image
        assert image["kind"] == "image"
        assert (image["width"], image["height"]) == (320, 256)
    assert not (tmp_path / "unused-home").exists()

    before = {path: path.read_bytes() for path in previews.iterdir()}
    code, error = _inspect(renamed, "--frames-dir", str(previews))
    assert code == 2
    assert "new directory" in error["error"]["message"]
    assert {path: path.read_bytes() for path in previews.iterdir()} == before

    damaged = tmp_path / "damaged.mp4"
    data = renamed.read_bytes()
    damaged.write_bytes(data[:len(data) // 2])
    code, error = _inspect(damaged)
    assert code == 2 and error["error_code"] == "INVALID_INPUT", error


@pytest.mark.parametrize(("color", "flags"), [("black", ["black_sample", "still_samples"]), ("red", ["still_samples"])])
def test_flags_for_black_and_static_clips(ffmpeg: str, tmp_path: Path, color: str, flags: list[str]) -> None:
    clip = tmp_path / "static.mp4"
    _make_media(ffmpeg, clip, "-i", f"color={color}:size=64x48:rate=6:duration=1", "-c:v", "mpeg4")
    code, report = _inspect(clip)
    assert code == 0, report
    assert report["flags"] == flags
    assert report["has_audio"] is False
    assert all(frame["near_black"] is (color == "black") for frame in report["frames"])
    assert all(frame["saved_path"] is None for frame in report["frames"])


@pytest.mark.parametrize(("ext", "mime"), [("png", "image/png"), ("jpg", "image/jpeg"), ("webp", "image/webp")])
def test_static_image(ffmpeg: str, tmp_path: Path, ext: str, mime: str) -> None:
    image = tmp_path / f"still.{ext}"
    if ext == "webp":
        # A 48x32 synthetic white frame made with cwebp -lossless. Some FFmpeg builds
        # can decode WebP without including the optional libwebp encoder.
        image.write_bytes(base64.b64decode("UklGRh4AAABXRUJQVlA4TBEAAAAvL8AHAAfQ//73v/+BiOh/AAA="))
    else:
        _make_media(
            ffmpeg, image, "-i", "color=white:size=48x32", "-frames:v", "1",
            "-threads", "1", "-update", "1",
        )
    code, report = _inspect(image)
    assert code == 0, report
    assert report["mime_type"] == mime
    assert (report["width"], report["height"]) == (48, 32)
    assert report["has_audio"] is False and report["duration_seconds"] is None
    assert report["flags"] == []
    assert report["frames"] == [{"index": 0, "near_black": False, "saved_path": None}]


@pytest.mark.parametrize("path_kind", ["missing", "url", "directory", "playlist"])
def test_invalid_local_input(tmp_path: Path, monkeypatch, path_kind: str) -> None:
    def forbid_tools(*args, **kwargs):
        pytest.fail("Reject invalid input before looking up tools")

    monkeypatch.setattr("gflow.media_inspect.shutil.which", forbid_tools)
    playlist = tmp_path / "disguised.mp4"
    playlist.write_bytes(b"#EXTM3U\nhttps://example.test/video.mp4\n")
    inputs = {"missing": tmp_path / "missing.mp4", "url": "https://example.test/video.mp4",
              "directory": tmp_path, "playlist": playlist}
    code, report = _inspect(inputs[path_kind])
    assert code == 2
    assert report["error_code"] == "INVALID_INPUT"
    assert report["error"]["charged"] == "no"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="Named pipes require mkfifo")
def test_named_pipe_is_rejected_without_reading(tmp_path: Path) -> None:
    pipe = tmp_path / "pipe.mp4"
    os.mkfifo(pipe)
    code, report = _inspect(pipe)
    assert code == 2
    assert "regular local file" in report["error"]["message"]


def test_missing_decoder_has_install_hint(tmp_path: Path, monkeypatch) -> None:
    image = tmp_path / "image.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n")
    monkeypatch.setenv("PATH", str(tmp_path))
    code, report = _inspect(image)
    assert code == 2
    assert "Install FFmpeg" in report["error"]["message"]
