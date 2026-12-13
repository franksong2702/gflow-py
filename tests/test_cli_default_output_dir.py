"""Regression tests: `upscale-image` and `image-layers` without `-o`.

Both commands fall back to `get_default_output_dir()` when no output path is
given. That name was never imported into `gflow.cli.main`, so the fallback
raised `NameError` and the commands crashed for anyone who omitted `-o`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from click.testing import CliRunner

from gflow.cli.main import CliState, cli


class _Layer:
    def __init__(self, index: int) -> None:
        self.index = index
        self.mime_type = "image/png"
        self.download_url = None

    def to_dict(self) -> dict[str, Any]:
        return {"index": self.index, "mime_type": self.mime_type}


class _FakeClient:
    def __init__(self) -> None:
        self.upsample_dest: Path | None = None

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def upsample_image(
        self, project: str | None, media_id: str, *, scale: str, output_path: Path, max_credits: int | None
    ) -> dict[str, Any]:
        self.upsample_dest = Path(output_path)
        return {
            "media_id": media_id,
            "project_id": project or "p1",
            "scale": scale,
            "ext": ".png",
            "bytes": 3,
            "data": b"abc",
            "saved_path": str(self.upsample_dest.with_suffix(".png")),
        }

    async def decompose_image_layers(self, project: str | None, media_id: str, *, prompt: str | None) -> list[_Layer]:
        return [_Layer(0), _Layer(1)]


def _setup(monkeypatch, tmp_path: Path) -> tuple[_FakeClient, Path]:
    out_dir = tmp_path / "out"
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GFLOW_OUTPUT_DIR", str(out_dir))
    fake = _FakeClient()
    monkeypatch.setattr(CliState, "make_client", lambda self: fake)
    return fake, out_dir


def test_upscale_image_without_output_uses_default_dir(monkeypatch, tmp_path: Path) -> None:
    from datetime import date
    from gflow import _model_policy

    monkeypatch.setattr(_model_policy, "_utc_today", lambda: date(2026, 12, 21))
    fake, out_dir = _setup(monkeypatch, tmp_path)
    res = CliRunner().invoke(cli, ["--json", "upscale-image", "media-123"])
    assert res.exit_code == 0, res.output
    assert not isinstance(res.exception, NameError)
    assert fake.upsample_dest == out_dir / "media-123_2k"


def test_image_layers_without_output_uses_default_dir(monkeypatch, tmp_path: Path) -> None:
    _setup(monkeypatch, tmp_path)
    res = CliRunner().invoke(cli, ["--json", "image-layers", "media-123"])
    assert res.exit_code == 0, res.output
    assert not isinstance(res.exception, NameError)
    assert '"index": 1' in res.output
