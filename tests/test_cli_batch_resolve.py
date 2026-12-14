"""Exercise production CLI state, simulated Flow reads and interrupted dispatches."""
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner

from gflow.cli._batch_state import exclusive_checkpoint
from gflow.cli.main import CliState, cli
from gflow.exceptions import GenerationError
from gflow.types import MediaItem, ProjectContents


def item(mid, project="proj", kind="image", status="completed"):
    return MediaItem(mid, project, media_type=kind, status=status, image_url="fake")


@pytest.fixture
def plan(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "home"))
    client = MagicMock()
    client.__aenter__.return_value = client
    client.generate_image = AsyncMock(side_effect=[[item("first")], KeyboardInterrupt(), [item("second")]])
    client.get_media = AsyncMock(side_effect=item)
    client.get_project_contents = AsyncMock()
    factory = MagicMock(side_effect=lambda: client)
    monkeypatch.setattr(CliState, "make_client", factory)
    path = tmp_path / "shots.json"
    path.write_text(json.dumps({"project_id": "proj", "steps": [
        {"op": "generate_image", "prompt": "private", "step_id": "a"},
        {"op": "generate_image", "prompt": "private", "step_id": "b", "base_image": "$a"},
    ]}))
    return client, factory, path, tmp_path / "shots.json.state.json"


def call(path, cmd, *args, ok=True):
    result = CliRunner().invoke(cli, ["--json", cmd, str(path), *args])
    assert (result.exit_code == 0) == ok, (result.output, result.exception)
    if result.exit_code == 130:
        return {}
    data = json.loads(result.output)
    assert data.get("error_code") != "INTERNAL"
    return data


def interrupted(plan):
    client, factory, path, _ = plan
    call(path, "batch", ok=False)
    assert client.generate_image.await_count == 2
    factory.reset_mock()
    info = call(path, "batch-status")
    assert info["current_step"] == "b" and info["status"] == "uncertain"
    assert "private" not in json.dumps(info)
    factory.assert_not_called()
    return info["revision"]


def resolve(path, rev, action, *args, step="b", ok=True):
    return call(path, "batch-resolve", "--step", step, "--expected-revision", rev,
                "--action", action, *args, ok=ok)


def test_found_verified_then_resume_skips_both(plan):
    client, factory, path, sidecar = plan
    rev = interrupted(plan)
    old = sidecar.read_bytes()
    for step, revision, mid in [("a", rev, "result"), ("b", rev, "first"), ("b", "stale", "result")]:
        resolve(path, revision, "found", "--media-id", mid, step=step, ok=False)
    factory.assert_not_called()
    assert sidecar.read_bytes() == old
    result = resolve(path, rev, "found", "--media-id", "result")
    assert result["submitted"] is False
    client.get_media.assert_awaited_once_with("result")
    assert call(path, "batch-status")["status"] == "completed"
    assert call(path, "batch", "--resume")["step_ids"] == {"a": "first", "b": "result"}
    assert client.generate_image.await_count == 2


def test_missing_no_session_reopens_only_one_step(plan):
    client, factory, path, _ = plan
    rev = interrupted(plan)
    resolve(path, rev, "retry", ok=False)
    assert resolve(path, rev, "missing")["status"] == "pending"
    resolve(path, rev, "missing", ok=False)
    factory.assert_not_called()
    assert client.generate_image.await_count == 2
    assert call(path, "batch", "--resume")["skipped_count"] == 1
    assert client.generate_image.await_count == 3


@pytest.mark.parametrize("bad", [item("other"), item("r", "other"), item("r", kind="video"),
                                 item("r", status="running"), item("r", status="failed")])
def test_invalid_media_preserves_block(plan, bad):
    client, _, path, sidecar = plan
    rev = interrupted(plan)
    old = sidecar.read_bytes()
    client.get_media.side_effect = [bad]
    resolve(path, rev, "found", "--media-id", "r", ok=False)
    assert sidecar.read_bytes() == old and client.generate_image.await_count == 2


def test_unscoped_media_requires_project_membership(plan):
    client, _, path, _ = plan
    rev = interrupted(plan)
    client.get_media.side_effect = [item("r", ""), item("r", "")]
    client.get_project_contents.side_effect = [ProjectContents("proj"), ProjectContents("proj", media=[item("r")])]
    resolve(path, rev, "found", "--media-id", "r", ok=False)
    resolve(path, rev, "found", "--media-id", "r")
    assert client.get_project_contents.await_count == 2


@pytest.mark.parametrize("mixed", [True, False])
def test_only_all_failed_can_retry(plan, mixed):
    client, factory, path, _ = plan
    doc = json.loads(path.read_text())
    doc["steps"][1]["count"] = 2
    path.write_text(json.dumps(doc))
    failure = GenerationError("failed", details={
        "settled_media_ids": ["x", "y"], "completed_media_ids": ["x"] if mixed else [],
        "failed_media_ids": ["y"] if mixed else ["x", "y"],
    })
    client.generate_image.side_effect = [[item("first")], failure, [item("next"), item("last")]]
    call(path, "batch", ok=False)
    factory.reset_mock()
    info = call(path, "batch-status")
    rev = info["revision"]
    if mixed:
        assert info["status"] == "uncertain"
        resolve(path, rev, "retry", ok=False)
        resolve(path, rev, "missing", ok=False)
        resolve(path, rev, "found", "--media-id", "x", ok=False)
        factory.assert_not_called()
        resolve(path, rev, "found", "--media-id", "x", "--accept-partial")
        assert call(path, "batch", "--resume")["skipped_count"] == 2
        assert client.generate_image.await_count == 2
    else:
        assert info["status"] == "failed"
        resolve(path, rev, "missing", ok=False)
        resolve(path, rev, "retry")
        factory.assert_not_called()
        assert client.generate_image.await_count == 2
        assert call(path, "batch", "--resume")["skipped_count"] == 1
        assert client.generate_image.await_count == 3


def test_busy_and_changed_plan_do_not_mutate_history(plan):
    _, factory, path, sidecar = plan
    rev = interrupted(plan)
    old = sidecar.read_bytes()
    with exclusive_checkpoint(sidecar):
        resolve(path, rev, "missing", ok=False)
        call(path, "batch", "--no-resume", ok=False)
    path.write_text(path.read_text().replace("private", "changed"))
    resolve(path, rev, "missing", ok=False)
    factory.assert_not_called()
    assert sidecar.read_bytes() == old


def test_legacy_checkpoint_no_attempt_id(plan):
    client, _, path, sidecar = plan
    interrupted(plan)
    doc = json.loads(sidecar.read_text())
    for row in next(iter(doc["scopes"].values())).values():
        for key in ("attempt_id", "completed_media_ids", "failed_media_ids"):
            row.pop(key, None)
    sidecar.write_text(json.dumps(doc))
    info = call(path, "batch-status")
    resolve(path, info["revision"], "found", "--media-id", "r")
    assert call(path, "batch", "--resume")["skipped_count"] == 2
    assert client.generate_image.await_count == 2


def test_repeated_interrupt_does_not_reuse_stale_revision(plan):
    client, _, path, _ = plan
    rev = interrupted(plan)
    resolve(path, rev, "missing")
    client.generate_image.side_effect = KeyboardInterrupt()
    call(path, "batch", ok=False)
    assert call(path, "batch-status")["revision"] != rev
    resolve(path, rev, "missing", ok=False)


def test_pause_allows_inspection_but_blocks_verification(plan):
    from gflow._mcp_pause import PauseStore
    from gflow.paths import get_active_profile

    _, factory, path, sidecar = plan
    rev = interrupted(plan)
    old = sidecar.read_bytes()
    PauseStore(get_active_profile(None)).record("risk")
    assert call(path, "batch-status")["revision"] == rev
    error = resolve(path, rev, "found", "--media-id", "r", ok=False)
    assert error["error_code"] == "RISK_CHALLENGED"
    factory.assert_not_called()
    assert sidecar.read_bytes() == old


@pytest.mark.parametrize("change", ["manifest", "sidecar"])
def test_concurrent_edit_during_lookup_not_overwritten(plan, change):
    client, _, path, sidecar = plan
    rev = interrupted(plan)
    old = sidecar.read_bytes()

    async def read(mid):
        if change == "manifest":
            path.write_text(path.read_text().replace("private", "new"))
        else:
            doc = json.loads(sidecar.read_text())
            doc["external"] = True
            sidecar.write_text(json.dumps(doc))
        return item(mid)

    client.get_media.side_effect = read
    resolve(path, rev, "found", "--media-id", "r", ok=False)
    if change == "manifest":
        assert sidecar.read_bytes() == old
    else:
        assert json.loads(sidecar.read_text())["external"]
    assert client.generate_image.await_count == 2


def test_incomplete_render_stops_before_later_steps(plan):
    client, _, path, _ = plan
    client.generate_image.side_effect = [[item("unfinished", status="running")]]
    client.poll_media = AsyncMock(return_value=[item("unfinished", status="running")])
    error = call(path, "batch", ok=False)
    client.poll_media.assert_awaited_once()
    assert error["error"]["next_action"] == "reconcile"
    assert client.generate_image.await_count == 1
    assert call(path, "batch-status")["current_step"] == "a"


def test_lock_excludes_a_second_process(plan):
    import subprocess
    import sys

    _, _, path, sidecar = plan
    rev = interrupted(plan)
    with exclusive_checkpoint(sidecar):
        result = subprocess.run(
            [sys.executable, "-m", "gflow", "--json", "batch-resolve", str(path),
             "--step", "b", "--expected-revision", rev, "--action", "missing"],
            capture_output=True, text=True, timeout=15,
        )
    assert result.returncode != 0
    assert "checkpoint busy" in result.stdout, result.stderr
    assert call(path, "batch-status")["revision"] == rev
