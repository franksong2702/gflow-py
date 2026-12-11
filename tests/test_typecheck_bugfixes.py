"""Regression tests for bugs surfaced by adding pyright to CI.

1. `FlowClient.upload_video` mutated a frozen `MediaItem` whenever Flow's response
   lacked duration or dimensions -> `FrozenInstanceError`.
2. `gflow image-layers --download` called a `FlowClient.download_url` that did not
   exist -> `AttributeError`.
3. `build_generate_video_req(count=0)` raised `UnboundLocalError` instead of a
   `ValidationError`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

import gflow._client.media as media_mod
from gflow._proto import build_generate_video_req
from gflow.cli.main import CliState, cli
from gflow.client import FlowClient
from gflow.exceptions import ValidationError

# Minimal bytes that pass the MP4 magic-byte sniff (`....ftyp`).
_FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64


class _FakeRpc:
    def __init__(self) -> None:
        self.downloaded: list[str] = []

    async def upload_video_scotty(self, project_id: str, data: bytes, **kwargs: Any) -> dict[str, Any]:
        # Flow response with no duration and no dimensions -> client must probe locally.
        return {"mediaId": "vid-1", "media": {"projectId": project_id}}

    async def download_bytes(self, url: str) -> tuple[bytes, str | None]:
        self.downloaded.append(url)
        return b"PNGDATA", "image/png"

    async def close(self) -> None:
        return None


def _client(tmp_path: Path) -> tuple[FlowClient, _FakeRpc]:
    rpc = _FakeRpc()
    return FlowClient(rpc, storage_state_path=tmp_path / "storage_state.json"), rpc  # type: ignore[arg-type]


async def test_upload_video_fills_probed_metadata_on_frozen_item(monkeypatch, tmp_path: Path) -> None:
    client, _ = _client(tmp_path)

    async def _pid(self: FlowClient, project_id: str | None) -> str:
        return "proj-1"

    monkeypatch.setattr(FlowClient, "resolve_project_id", _pid)
    monkeypatch.setattr(media_mod, "measure_mp4_duration", lambda data: 6.5)
    monkeypatch.setattr(media_mod, "measure_mp4_dimensions", lambda data: (1280, 720))

    item = await client.upload_video("proj-1", _FAKE_MP4, file_name="clip.mp4", wait=False)

    assert item.id == "vid-1"
    assert item.duration_seconds == 6.5
    assert (item.width, item.height) == (1280, 720)
    assert item.dimensions_source == "measured_mp4"


async def test_flow_client_download_url_writes_file(tmp_path: Path) -> None:
    client, rpc = _client(tmp_path)
    out = await client.download_url("https://flow-content.google/layer0", tmp_path / "sub" / "layer.png")
    assert out.read_bytes() == b"PNGDATA"
    assert rpc.downloaded == ["https://flow-content.google/layer0"]
    with pytest.raises(ValidationError):
        await client.download_url("", tmp_path / "x.png")


class _Layer:
    def __init__(self, index: int) -> None:
        self.index = index
        self.mime_type = "image/png"
        self.download_url = f"https://flow-content.google/layer{index}"

    def to_dict(self) -> dict[str, Any]:
        return {"index": self.index, "mime_type": self.mime_type, "download_url": self.download_url}


class _LayersClient:
    def __init__(self) -> None:
        self.saved: list[Path] = []

    async def __aenter__(self) -> _LayersClient:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def decompose_image_layers(self, project: str | None, media_id: str, *, prompt: str | None) -> list[_Layer]:
        return [_Layer(0), _Layer(1)]

    async def download_url(self, url: str, output_path: Path) -> Path:
        self.saved.append(Path(output_path))
        return Path(output_path)


def test_cli_image_layers_download(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "home"))
    fake = _LayersClient()
    monkeypatch.setattr(CliState, "make_client", lambda self: fake)
    out_dir = tmp_path / "layers"
    res = CliRunner().invoke(cli, ["--json", "image-layers", "m1", "--download", "-o", str(out_dir)])
    assert res.exit_code == 0, res.output
    assert [p.name for p in fake.saved] == ["layer_00.png", "layer_01.png"]
    assert '"saved_path"' in res.output
    # The real FlowClient must expose the method the CLI calls.
    assert callable(getattr(FlowClient, "download_url", None))


@pytest.mark.parametrize("count", [0, -1])
def test_generate_video_req_rejects_non_positive_count(count: int) -> None:
    with pytest.raises(ValidationError):
        build_generate_video_req("proj-1", "a prompt", count=count)
