"""Exercise Click and the real download writer with offline generation and media bytes."""

import json

import pytest
from click.testing import CliRunner

from gflow.cli.main import CliState, FlowClient, cli
from gflow.types import MediaItem


class _OfflineClient:
    download_media = FlowClient.download_media

    def __init__(self):
        self.calls = 0
        self._rpc = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def get_media(self, mid):
        self.reads = getattr(self, "reads", []) + [mid]
        return MediaItem(mid, "p", image_url=mid.replace("asset", "image"))

    async def download_bytes(self, url):
        return url.encode(), "image/png"

    async def generate_image(self, *args, count, **kwargs):
        self.calls += 1
        return [
            MediaItem(id=f"asset-{i}", project_id="p", media_type="image", image_url=f"image-{i}")
            for i in range(1, count + 1)
        ]

    generate_video = edit_video = generate_image


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "home"))
    fake = _OfflineClient()
    monkeypatch.setattr(CliState, "make_client", lambda self: fake)
    return fake


def _assert_outputs(rows, expected):
    assert [row["saved_path"] for row in rows] == [str(path) for path in expected]
    assert [path.read_bytes() for path in expected] == [b"image-1", b"image-2"]


@pytest.mark.parametrize("command", [["generate", "image"], ["generate", "video"], ["edit", "video-id"]])
def test_explicit_output_preserves_both_results(client, tmp_path, command):
    out = tmp_path / "shot.v1.png"
    result = CliRunner().invoke(cli, ["--json", *command, "prompt", "-n", "2", "-d", "-o", str(out)])
    assert result.exit_code == 0, result.output
    _assert_outputs(json.loads(result.output), [out, tmp_path / "shot.v1_2.png"])


def test_directory_keeps_media_names(client, tmp_path):
    result = CliRunner().invoke(cli, ["--json", "generate", "image", "prompt", "-n", "2", "-d", "-o", str(tmp_path)])
    assert result.exit_code == 0, result.output
    _assert_outputs(json.loads(result.output), [tmp_path / f"gflow_image_asset-{i}.png" for i in (1, 2)])


@pytest.mark.parametrize("op", ["generate_image", "generate_video"])
def test_batch_resumes_only_complete_set(client, tmp_path, op):
    out = tmp_path / "take"
    second = tmp_path / "take_2"
    step = {"op": op, "step_id": "s", "prompt": "test", "count": 2, "download": True, "output": str(out)}
    manifest = tmp_path / "batch.json"
    manifest.write_text(json.dumps({"steps": [step]}))
    args = ["--json", "batch", "--resume", str(manifest)]
    runner = CliRunner()
    first = runner.invoke(cli, args)
    assert first.exit_code == 0, first.output
    _assert_outputs(json.loads(first.output)["results"][0]["items"], [out, second])

    replay = runner.invoke(cli, args)
    assert replay.exit_code == 0, replay.output
    assert json.loads(replay.output)["skipped_count"] == 1
    assert json.loads(replay.output)["step_ids"]["s"] == "asset-1"
    assert client.calls == 1

    second.write_bytes(b"")
    partial = runner.invoke(cli, args)
    assert partial.exit_code == 0, partial.output
    assert client.reads == ["asset-2"]
    assert second.read_bytes() == b"image-2"
    assert client.calls == 1

    step["skip_existing"] = False
    manifest.write_text(json.dumps({"steps": [step]}))
    regenerated = runner.invoke(cli, args)
    assert regenerated.exit_code == 0, regenerated.output
    assert client.calls == 2
    _assert_outputs(json.loads(regenerated.output)["results"][0]["items"], [out, second])


@pytest.mark.parametrize("count", [0, 5, "bad"])
def test_invalid_count_cannot_skip_or_submit(client, tmp_path, count):
    out = tmp_path / "take.png"
    out.write_bytes(b"existing")
    step = {"op": "generate_image", "count": count, "output": str(out), "download": True}
    result = CliRunner().invoke(cli, ["--json", "batch", "--resume", "-"], input=json.dumps({"steps": [step]}))
    assert result.exit_code != 0
    assert json.loads(result.output)["error_code"] == "INVALID_INPUT"
    assert client.calls == 0
    assert out.read_bytes() == b"existing"


def _run_batch(tmp_path, **options):
    manifest = tmp_path / "plan.json"
    step = dict(op="generate_image", step_id="s", prompt="private text", count=2)
    step.update(options)
    manifest.write_text(json.dumps({"project_id": "p", "steps": [step]}))
    return CliRunner().invoke(cli, ["--json", "batch", "--resume", str(manifest)])


def test_failed_download_keeps_every_id(client, tmp_path, monkeypatch):
    out = tmp_path / "file.png"
    original = client.download_bytes

    async def interrupt(url):
        if url == "image-2":
            raise OSError("disk full")
        return await original(url)

    monkeypatch.setattr(client, "download_bytes", interrupt)
    assert _run_batch(tmp_path, download=True, output=str(out)).exit_code != 0
    raw = (tmp_path / "plan.json.state.json").read_text()
    assert "asset-1" in raw and "asset-2" in raw
    assert "private text" not in raw and "image-2" not in raw
    monkeypatch.setattr(client, "download_bytes", original)
    result = _run_batch(tmp_path, download=True, output=str(out))
    assert result.exit_code == 0, result.output
    assert client.calls == 1 and client.reads == ["asset-2"]


def test_no_download_and_changed_inputs(client, tmp_path):
    for _ in range(2):
        assert _run_batch(tmp_path).exit_code == 0
    assert client.calls == 1
    assert _run_batch(tmp_path, prompt="revision").exit_code == 0
    assert _run_batch(tmp_path, prompt="revision", model="lite").exit_code == 0
    assert client.calls == 3


def test_wait_interrupt_is_durable(client, tmp_path, monkeypatch):
    async def interrupt(*args, **kwargs):
        client.calls += 1
        raise KeyboardInterrupt

    monkeypatch.setattr(client, "generate_image", interrupt)
    assert _run_batch(tmp_path).exit_code != 0
    assert "uncertain" in (tmp_path / "plan.json.state.json").read_text()
    result = _run_batch(tmp_path)
    assert json.loads(result.output)["error"]["next_action"] == "reconcile"
    assert client.calls == 1


def test_changed_input_ignores_old_file(client, tmp_path):
    out = tmp_path / "prior.png"
    for prompt in ("first", "second"):
        assert _run_batch(tmp_path, prompt=prompt, download=True, output=str(out)).exit_code == 0
    assert client.calls == 2


def test_partial_quota_keeps_uncertain_stop(client, tmp_path, monkeypatch):
    from gflow.exceptions import QuotaExceededError

    async def partial(*args, **kwargs):
        client.calls += 1
        raise QuotaExceededError("quota", details={"settled_media_ids": ["good", "failed"]})

    monkeypatch.setattr(client, "generate_image", partial)
    assert _run_batch(tmp_path).exit_code == 4
    result = _run_batch(tmp_path)
    error = json.loads(result.output)["error"]
    assert error["next_action"] == "reconcile"
    assert error["details"]["media_ids"] == ["good", "failed"]
    assert client.calls == 1


def test_default_file_resume_and_explicit_fresh_run(client, tmp_path):
    path = tmp_path / "shots.json"
    plan = {"project_id": "p", "steps": [{"op": "generate_image", "prompt": "private", "count": 2}]}
    path.write_text(json.dumps(plan))
    args = ["--json", "batch", str(path)]
    runner = CliRunner()
    assert runner.invoke(cli, args).exit_code == 0
    state = tmp_path / "shots.json.state.json"
    assert "private" not in state.read_text()
    assert state.stat().st_mode & 0o077 == 0
    second = json.loads(runner.invoke(cli, args).output)
    assert second["skipped_count"] == 1 and client.calls == 1
    assert [r["id"] for r in second["results"][0]["items"]] == ["asset-1", "asset-2"]
    plan["resume"] = True
    path.write_text(json.dumps(plan))
    assert runner.invoke(cli, [*args, "--no-resume"]).exit_code == 0
    assert client.calls == 2
    assert runner.invoke(cli, args).exit_code == 0
    assert client.calls == 2


def test_default_interrupt_stops_next_plain_run(client, tmp_path, monkeypatch):
    async def interrupt(*args, **kwargs):
        client.calls += 1
        raise KeyboardInterrupt

    monkeypatch.setattr(client, "generate_image", interrupt)
    path = tmp_path / "shots.json"
    path.write_text(json.dumps({"steps": [{"op": "generate_image", "prompt": "test"}]}))
    args = ["--json", "batch", str(path)]
    assert CliRunner().invoke(cli, args).exit_code != 0
    result = CliRunner().invoke(cli, args)
    assert json.loads(result.output)["error"]["next_action"] == "reconcile"
    assert client.calls == 1


@pytest.mark.parametrize("corrupt", [
    {"projects": {"default": {"root": {"id": "p"}}}},
    {"projects": {"default": {"root": {"signature": "bad"}}}},
    {"projects": []}, {"scopes": {"default:p": []}},
    {"scopes": {"default:p": {"step_0": {"media_ids": [{}]}}}},
])
def test_corrupt_checkpoint_stops_before_project(client, tmp_path, monkeypatch, corrupt):
    monkeypatch.setattr(CliState, "make_client", lambda self: pytest.fail("opened a session"))
    path = tmp_path / "shots.json"
    path.write_text(json.dumps({"create_project": "test", "steps": [{"op": "generate_image"}]}))
    state = tmp_path / "shots.json.state.json"
    original = json.dumps({"scopes": {}, **corrupt})
    state.write_text(original)
    result = CliRunner().invoke(cli, ["--json", "batch", str(path)])
    assert result.exit_code != 0
    assert json.loads(result.output)["error"]["next_action"] == "reconcile"
    assert state.read_text() == original


def test_default_upload_checkpoint_omits_private_fields(client, tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    source = tmp_path / "private-photo.jpg"
    source.write_bytes(b"fake")
    upload = AsyncMock(return_value=MediaItem("a", "p", image_url="signed-link", prompt="secret"))
    monkeypatch.setattr(client, "upload_image", upload, raising=False)
    path = tmp_path / "shots.json"
    path.write_text(json.dumps({"steps": [{"op": "upload_image", "path": str(source)}]}))
    for _ in range(2):
        result = CliRunner().invoke(cli, ["--json", "batch", str(path)])
        assert result.exit_code == 0, result.output
    upload.assert_awaited_once()
    raw = (tmp_path / "shots.json.state.json").read_text()
    assert all(value not in raw for value in ("private-photo", "signed-link", "secret"))


def test_stdin_state_and_dry_run(client, tmp_path):
    state = tmp_path / "progress.json"
    plan = json.dumps({"state_file": str(state), "steps": [{"op": "generate_image", "prompt": "shot"}]})
    runner = CliRunner()
    args = ["--json", "batch", "-"]
    dry = runner.invoke(cli, [*args, "--dry-run", "--offline"], input=plan)
    assert dry.exit_code == 0, dry.output
    assert not state.exists() and client.calls == 0
    for _ in range(2):
        result = runner.invoke(cli, args, input=plan)
        assert result.exit_code == 0, result.output
    assert state.exists() and client.calls == 1


def test_legacy_video_upload_requires_review(client, tmp_path, monkeypatch):
    from gflow.cli.batch import _batch_file_sig
    monkeypatch.setenv("GFLOW_PROFILE", "test")
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"offline")
    path = tmp_path / "plan.json"
    path.write_text(json.dumps({"project_id": "p", "steps": [
        {"op": "upload_video", "path": str(source), "trim_start": 1}
    ]}))
    cached = {"op": "upload_video", "media_id": "old", "source_sig": _batch_file_sig(source)}
    (tmp_path / "plan.json.state.json").write_text(json.dumps({"scopes": {"test:p": {"step_0": cached}}}))
    result = CliRunner().invoke(cli, ["--json", "batch", str(path)])
    assert json.loads(result.output)["error"]["next_action"] == "reconcile"


@pytest.mark.parametrize("change", ["none", "new", "prompt", "project", "dependency", "skip", "fresh", "count"])
def test_retired_tail_checked_before_billable_prefix(client, tmp_path, monkeypatch, change):
    from datetime import date
    from gflow import _model_policy

    plan = tmp_path / "plan.json"
    first = dict(op="generate_image", step_id="first", prompt="source", download=False)
    old = dict(op="generate_image", step_id="old", model="pro", refs=["$first"],
               prompt="old", count=2, download=False)
    steps = [first, old]

    def run():
        plan.write_text(json.dumps({"steps": steps, "project_id": "p"}))
        args = ["--json", "batch", str(plan)]
        return CliRunner().invoke(cli, args + (["--no-resume"] if change == "fresh" else []))

    monkeypatch.setattr(_model_policy, "_utc_today", lambda: date(2026, 12, 21))
    assert run().exit_code == 0 and client.calls == 2
    monkeypatch.setattr(_model_policy, "_utc_today", lambda: date(2026, 12, 22))
    steps.insert(0, dict(first, step_id="billable"))
    if change == "new":
        steps.append(dict(old, step_id="new"))
    elif change == "prompt":
        old["prompt"] = "changed"
    elif change == "project":
        old["project_id"] = "other"
    elif change == "dependency":
        first["prompt"] = "changed"
    elif change == "skip":
        old["skip_existing"] = False
    elif change == "count":
        old["count"] = 1
    result = run()
    if change == "none":
        assert result.exit_code == 0, result.output
        assert client.calls == 3
        assert json.loads(result.output)["results"][-1]["skipped"]
    else:
        assert result.exit_code == 2 and "retired" in result.output
        assert client.calls == 2


@pytest.mark.parametrize("model,seconds", [(None, 4), ("fast", 8), ("omni", 4)])
def test_cli_and_batch_video_duration(client, tmp_path, monkeypatch, model, seconds):
    from unittest.mock import AsyncMock

    generate = AsyncMock(wraps=client.generate_video)
    monkeypatch.setattr(client, "generate_video", generate)
    step = dict(op="generate_video", prompt="start", download=False)
    args = ["--json", "generate", "video", "start"]
    if model:
        step["model"] = model
        args.extend(["--model", model])
    runner = CliRunner()
    assert runner.invoke(cli, args).exit_code == 0
    result = runner.invoke(cli, ["--json", "batch", "-"], input=json.dumps({"steps": [step]}))
    assert result.exit_code == 0, result.output
    assert generate.await_count == 2
    for call in generate.await_args_list:
        assert call.kwargs["model"] == (model or "omni")
        assert call.kwargs["duration_seconds"] == seconds
