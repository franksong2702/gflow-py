"""Real Click entry points with isolated account markers and offline clients."""
import json
import os
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner

from gflow._mcp_pause import PauseStore
from gflow.cli.main import CliState, cli
from gflow.types import MediaItem, Project


@pytest.fixture
def profile(monkeypatch, tmp_path):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.setenv("GFLOW_PROFILE", "work")
    monkeypatch.setattr(CliState, "make_client", lambda self: pytest.fail("unexpected client"))
    return PauseStore("work")


def run(*args, manifest=None):
    return CliRunner().invoke(cli, ["--json", *args], input=json.dumps(manifest) if manifest else None)


@pytest.mark.parametrize("args", [
    ["generate", "image", "sample"], ["generate", "video", "sample"],
    ["edit", "source", "test"], ["extend", "source", "test"],
    ["upscale-image", "m"], ["image-layers", "m"], ["upsample", "m"],
    ["frame-save", "video"], ["create", "title"], ["rename", "title"],
    ["delete", "id", "--yes"], ["scene", "create", "title"],
    ["scene", "add", "id", "clip"], ["scene", "export", "id"],
    ["upload", __file__], ["upload-video", __file__],
])
def test_risk_blocks_before_opening_client(profile, args):
    profile.record("risk")
    result = run(*args)
    assert result.exit_code == 6, result.output
    error = json.loads(result.output)["error"]
    assert error["code"] == "RISK_CHALLENGED"
    assert error["details"]["resume_command"] == "gflow -p work mcp resume --reason risk --confirm"


@pytest.mark.parametrize("reason,code", [("risk", 6), ("quota", 4)])
@pytest.mark.parametrize("flags", [[], ["--resume"]])
def test_batch_guard_precedes_project_creation(profile, reason, code, flags):
    profile.record(reason)
    plan = {"create_project": "title", "steps": [{"op": "generate-video", "prompt": "test"}]}
    result = run("batch", "-", *flags, manifest=plan)
    assert result.exit_code == code, result.output
    report = run("batch", "-", "--dry-run", "--offline", manifest=plan)
    assert report.exit_code == 0, report.output


def test_quota_blocks_only_renders_and_resume_reenables_cli(profile, monkeypatch):
    profile.record("quota")
    client = MagicMock()
    client.__aenter__.return_value = client
    client.generate_video = AsyncMock(return_value=[MediaItem("id", None)])
    client.create_project = AsyncMock(return_value=Project(id="p", title="test"))
    client.list_projects = AsyncMock(return_value=[])
    monkeypatch.setattr(CliState, "make_client", lambda self: client)
    assert run("generate", "video", "test").exit_code == 4
    assert run("scene", "export", "scene").exit_code == 4
    client.generate_video.assert_not_called()
    assert run("create", "test", "--no-use").exit_code == 0
    assert run("list").exit_code == 0
    profile.record("risk")
    for marker in profile._markers("risk"):
        os.utime(marker, (1, 1))
    for reason in ("risk", "quota"):
        assert run("mcp", "resume", "--reason", reason, "--confirm").exit_code == 0
    result = run("generate", "video", "test")
    assert result.exit_code == 0, result.output
    client.generate_video.assert_awaited_once()


def test_batch_detects_pause_between_steps(profile, monkeypatch):
    client = MagicMock()
    client.__aenter__.return_value = client

    async def create(*args):
        profile.record("risk")
        return Project(id="p", title="test")

    client.create_project = AsyncMock(side_effect=create)
    monkeypatch.setattr(CliState, "make_client", lambda self: client)
    result = run("batch", "-", manifest={"steps": [{"op": "create_project"}, {"op": "generate_image", "prompt": "test"}]})
    assert result.exit_code == 6, result.output
    assert json.loads(result.output)["error"]["details"]["failed_step_index"] == 1
    client.generate_image.assert_not_called()


def test_storage_error_is_not_an_account_flag(profile, monkeypatch):
    def unreadable(self):
        raise PermissionError

    monkeypatch.setattr(PauseStore, "active", unreadable)
    result = run("generate", "video", "test")
    assert result.exit_code == 1
    error = json.loads(result.output)["error"]
    assert error["code"] == "INTERNAL"
    assert error["details"]["cause"] == "PAUSE_STATE_UNREADABLE"
    assert "GFLOW_HOME" in error["message"]
