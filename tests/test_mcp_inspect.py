"""MCP Scene Builder export inspection against isolated files and synthetic MP4s."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastmcp.exceptions import ToolError

from gflow.mcp import tools_inspect
from gflow.mcp._fileroutes import EXPORT_RETENTION_SECONDS
from gflow.mcp._jobs import JOB_RETENTION_SECONDS, JobStore
from gflow.mcp.server import create_server


_JOB = "job_0123456789abcdef"
_SCENE = "scene-0123456"
_TOOL = "flow_inspect_export"
_TEST_MP4_HEADER = b"\x00\x00\x00\x14ftypisom\x00\x00\x00\x00isom"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    (tmp_path / "exports").mkdir()
    return tmp_path


def _prohibit_client() -> Any:
    pytest.fail("Inspection called the Flow client")


def _seed(
    home: Path, data: bytes = _TEST_MP4_HEADER, *, filename: str | None = None,
    **change: Any,
) -> tuple[JobStore, Path]:
    path = home / "exports" / (filename or f"gflow_scene_{_JOB}.mp4")
    path.write_bytes(data)
    record = {
        "job_id": _JOB, "profile": "review", "op": "scene_export", "kind": "scene_export",
        "status": "completed", "scene_id": _SCENE, "created_at_epoch": int(time.time()),
        "file_size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
        "export_filename": path.name, "saved_path": str(path),
        "upstream_mp4_url": "https://example.test/secret-export",
        **change,
    }
    store_file = home / "jobs.json"
    store_file.write_text(json.dumps({"jobs": {_JOB: record}}), encoding="utf-8")
    return JobStore(store_file), path


def _result(value: Any) -> dict[str, Any]:
    if value.structured_content is not None:
        return value.structured_content
    return json.loads(value.content[0].text)


async def _reject(server: Any, job_id: str, code: str) -> str:
    with pytest.raises(ToolError) as caught:
        await server.call_tool(_TOOL, {"job_id": job_id})
    error = json.loads(str(caught.value))
    assert error["error_code"] == code
    assert error["error"]["charged"] == "no"
    return error["error"]["message"]


@pytest.fixture
def video(home: Path) -> bytes:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and FFprobe are needed for synthetic MP4 inspection")
    clip = home / "synthetic.mp4"
    subprocess.run(
        [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=black:size=80x48:rate=5:duration=1",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=8000:duration=1",
         "-c:v", "mpeg4", "-c:a", "aac", str(clip)],
        timeout=15, check=True, stdin=subprocess.DEVNULL,
    )
    return clip.read_bytes()


@pytest.mark.parametrize("restricted", [False, True])
async def test_inspect_export_offline_after_restart(home: Path, video: bytes, restricted: bool) -> None:
    jobs, _ = _seed(home, video)
    server = create_server(profile="review", client_factory=_prohibit_client, job_store=jobs, restricted=restricted)
    report = _result(await server.call_tool(_TOOL, {"job_id": _JOB}))
    assert report == {
        "ok": True, "job_id": _JOB, "mime_type": "video/mp4", "file_size_bytes": len(video), "decoded": True,
        "width": 80, "height": 48, "duration_seconds": pytest.approx(1.0, abs=0.05), "has_audio": True,
        "decoded_visual_frames": 5, "flags": ["black_sample", "still_samples"],
        "frames": [{"index": i, "near_black": True} for i in (0, 2, 4)],
    }


async def test_export_job_stamps_profile_and_matches_inspection(home: Path, video: bytes) -> None:
    class SceneClient:
        async def __aenter__(self) -> Any:
            return self

        async def export_scene_mp4(self, project_id: str, scene_id: str, *, output_path: Path) -> tuple[str, Path]:
            output_path.write_bytes(video)
            return "https://example.test/secret-export", output_path

    server = create_server(profile="review", client_factory=SceneClient)
    response = _result(await server.call_tool(
        "flow_scene_export_mp4", {"project_id": "project-1", "scene_id": _SCENE},
    ))
    assert response["profile"] == "review"
    restarted = create_server(profile="review", client_factory=_prohibit_client)
    report = _result(await restarted.call_tool(_TOOL, {"job_id": response["job_id"]}))
    assert report["decoded"] and report["job_id"] == response["job_id"]


@pytest.mark.parametrize(("case", "code", "message"), [
    ("missing", "NOT_FOUND", "missing"),
    ("foreign-profile", "NOT_FOUND", "profile"),
    ("unstamped", "NOT_FOUND", "profile"),
    ("wrong-kind", "NOT_FOUND", "profile"),
    ("wrong-op", "NOT_FOUND", "profile"),
    ("incomplete", "NOT_FOUND", "profile"),
    ("expired-job", "NOT_FOUND", "not found"),
    ("expired-file", "NOT_FOUND", "expired"),
    ("tampered-bytes", "INVALID_INPUT", "checksum"),
    ("tampered-size", "INVALID_INPUT", "size"),
    ("no-checksum", "INVALID_INPUT", "checksum"),
    ("oversize", "INVALID_INPUT", "512 MiB"),
    ("foreign-saved-path", "INVALID_INPUT", "managed export"),
    ("filename-mismatch", "INVALID_INPUT", "name"),
    ("file-symlink", "INVALID_INPUT", "safely"),
    ("directory-symlink", "INVALID_INPUT", "safely"),
    ("hard-link", "INVALID_INPUT", "links"),
    ("corrupt-metadata", "INVALID_INPUT", "MP4"),
])
async def test_rejected_export_before_decode(home: Path, monkeypatch, case: str, code: str, message: str) -> None:
    def deny_decode(*args, **kwargs):
        pytest.fail("Inspection decoded an unverified export")

    monkeypatch.setattr(tools_inspect, "inspect_media", deny_decode)
    stale = int(time.time()) - max(EXPORT_RETENTION_SECONDS, JOB_RETENTION_SECONDS) - 20
    changes = {
        "foreign-profile": {"profile": "other"}, "unstamped": {"profile": None},
        "wrong-kind": {"kind": "media"}, "wrong-op": {"op": "image_generation"},
        "incomplete": {"status": "running"}, "expired-job": {"created_at_epoch": stale},
        "no-checksum": {"sha256": None}, "oversize": {"file_size_bytes": 2**30},
        "foreign-saved-path": {"saved_path": str(home / "unmanaged.mp4")},
        "filename-mismatch": {"export_filename": "gflow_scene_job_0000000000000000.mp4"},
    }
    data = b"not a video" if case == "corrupt-metadata" else _TEST_MP4_HEADER
    jobs, export = _seed(home, data, **changes.get(case, {}))
    if case == "missing":
        export.unlink()
    elif case == "expired-file":
        os.utime(export, (stale, stale))
    elif case == "tampered-bytes":
        export.write_bytes(data[:-1] + b"x")
    elif case == "tampered-size":
        export.write_bytes(data + b"x")
    elif case == "file-symlink":
        other = export.rename(home / "unmanaged.mp4")
        export.symlink_to(other)
    elif case == "directory-symlink":
        original_dir = export.parent
        other_dir = original_dir.rename(home / "unmanaged-exports")
        original_dir.symlink_to(other_dir, target_is_directory=True)
    elif case == "hard-link":
        os.link(export, home / "unmanaged.mp4")
    server = create_server(profile="review", client_factory=_prohibit_client, job_store=jobs, restricted=True)
    failure = await _reject(server, _JOB, code)
    assert message in failure and str(home) not in failure


@pytest.mark.parametrize("unauthorized", ["../exports", "/tmp/private", "https://example.test/secret"])
async def test_inspect_rejects_non_job_inputs(home: Path, unauthorized: str) -> None:
    server = create_server(profile="review", client_factory=_prohibit_client)
    message = await _reject(server, unauthorized, "INVALID_INPUT")
    assert unauthorized not in message


async def test_cancelled_inspection_keeps_active_slot(home: Path, monkeypatch) -> None:
    jobs, original = _seed(home)
    started = threading.Event()
    release = threading.Event()
    blocked_once = True

    def decode(snapshot: Path) -> dict[str, Any]:
        nonlocal blocked_once
        assert snapshot != original and snapshot.read_bytes() == _TEST_MP4_HEADER
        if blocked_once:
            blocked_once = False
            started.set()
            assert release.wait(timeout=5)
            assert snapshot.read_bytes() == _TEST_MP4_HEADER
        return {**dict.fromkeys(tools_inspect._RESULT_FIELDS), "frames": []}

    monkeypatch.setattr(tools_inspect, "inspect_media", decode)
    server = create_server(profile="review", client_factory=_prohibit_client, job_store=jobs)
    task = asyncio.create_task(server.call_tool(_TOOL, {"job_id": _JOB}))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert "already running" in await _reject(server, _JOB, "RATE_LIMITED")
        original.write_bytes(b"replaced after verification")
    finally:
        release.set()
    # Wait until the retained worker has released its slot. The next call then
    # verifies the managed file again and notices the change.
    async with asyncio.timeout(3):
        while True:
            try:
                await server.call_tool(_TOOL, {"job_id": _JOB})
            except ToolError as exc:
                code = json.loads(str(exc))["error_code"]
                if code == "INVALID_INPUT":
                    break
                assert code == "RATE_LIMITED"
            else:
                pytest.fail("Tampered export was inspected")
            await asyncio.sleep(0.02)
