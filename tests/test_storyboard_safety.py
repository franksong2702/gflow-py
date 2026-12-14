"""Offline file-batch regressions for reference stills and portrait clips."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner

from gflow._mcp_pause import PauseStore
from gflow._recaptcha import _parse_mutation_response
from gflow.cli.main import CliState, cli
from gflow.types import MediaItem, ModelVariant

A = "10000000-0000-4000-8000-000000000001"
B = "10000000-0000-4000-8000-000000000002"


def shot(seconds):
    return dict(op="generate_video", step_id="clip", prompt="test", aspect="9:16",
                model="omni", resolution="720p", duration=seconds, count=1,
                start_frame=A, end_frame=B, wait=False)


def still():
    return dict(op="generate_image", step_id="key", model="3", aspect="9:16",
                count=1, refs=[A, B], prompt="test", wait=False)


def price(key, cost):
    return ModelVariant(key=key, family_id="demo", family_title="demo", enabled=True,
                        kind="image" if key.startswith("BELUGA") else "video", credits_by_tier={1: cost})


@pytest.fixture
def story(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("GFLOW_MAX_CREDITS", raising=False)
    fake = MagicMock()
    fake.__aenter__.return_value = fake
    fake.list_models = AsyncMock(return_value=[
        price("BELUGA_THINKING_MED", 0),
        *(price(f"macaron_cookie_i2v_{n}s", 3*n) for n in (12,13)),
        *(price(f"macaron_cookie_i2v_fl_{n}s", 3*n) for n in (3, 5, 6, 10)),
    ])
    fake.get_credits = AsyncMock(return_value=SimpleNamespace(service_tier=1, paygate_tier=2))
    fake.upload_image = AsyncMock(return_value=MediaItem(A, "project", media_type="image"))
    fake.generate_image = AsyncMock(return_value=[MediaItem("output", "project", status="running")])
    fake.generate_video = AsyncMock(return_value=[MediaItem("output", "project", status="running")])
    monkeypatch.setattr(CliState, "make_client", lambda self: fake)
    plan = dict(project_id="project", steps=[shot(10)], max_credits=60)
    source = tmp_path / "plan.json"

    def run(*args, ok=True, command="batch"):
        source.write_text(json.dumps(plan))
        result = CliRunner().invoke(cli, ["-p", "test", "--json", command, *args, str(source)])
        assert (result.exit_code == 0) == ok, (result.output, result.exception)
        return json.loads(result.output)
    return plan, fake, run


@pytest.mark.parametrize("image", [False, True])
def test_after_generation_refusal_resuming_profile_cannot_replay(story, image):
    plan, fake, run = story
    plan["steps"] = [still() if image else shot(10)]
    op = "ogiZ0b" if image else "nprQif"
    send = fake.generate_image if image else fake.generate_video
    def refusal(*args, **kwargs):
        frame = ["wrb.fr", op, None, None, None, [7, None, [["type.googleapis.com/PublicAitkError", [49]]]]]
        return _parse_mutation_response(op, dict(status=200, text=json.dumps([frame])))
    send.side_effect = refusal
    error = run("--resume", ok=False)["error"]
    pause = PauseStore("test")
    assert pause.active() == "risk"
    assert error["charged"] == "maybe" and error["next_action"] == "reconcile"
    status = run(command="batch-status")
    assert status["status"] == "uncertain"
    assert status["budget"]["estimated_committed"] == (0 if image else 30)
    assert len(status["budget"]["entries"]) == 1
    pause.clear("risk")  # isolated test only
    run("--resume", ok=False)
    saved = MediaItem("saved", "project", media_type="image" if image else "video",
                      status="completed", image_url="fake" if image else None,
                      video_url=None if image else "fake")
    fake.get_media = AsyncMock(return_value=saved)
    result = run("--step", plan["steps"][0]["step_id"], "--expected-revision", str(status["revision"]),
                 "--action", "found", "--media-id", "saved", command="batch-resolve")
    assert result["submitted"] is False
    assert run("--resume")["skipped_count"] == 1
    send.assert_awaited_once()


@pytest.mark.parametrize("seconds", [3, 5, 6, 10])
def test_approved_clip_price_change_stops_even_with_remaining_budget(story, seconds):
    plan, fake, run = story
    step = shot(seconds)
    plan["steps"] = [step]
    quote = run("--dry-run")["steps"][0]
    assert quote["estimated_credits"] == 3 * seconds
    step["expected_quote"] = quote["quote_id"]
    assert step["expected_quote"]
    next(m for m in fake.list_models.return_value if m.key == quote["model_key"]).credits_by_tier[1] += 1
    run("--resume", ok=False)
    fake.generate_video.assert_not_awaited()


def test_zero_price_still_fails_closed_after_change_without_manifest_budget(story):
    plan, fake, run = story
    del plan["max_credits"]
    plan["steps"] = [still()]
    plan["steps"][0]["expected_quote"] = run("--dry-run")["steps"][0]["quote_id"]
    fake.list_models.return_value[0].credits_by_tier[1] = 1
    run("--resume", ok=False)
    fake.generate_image.assert_not_awaited()


def test_precheck_before_both_uploads_and_resume_by_id(story, tmp_path, monkeypatch):
    plan, fake, run = story
    folder = tmp_path / "other"
    folder.mkdir()
    monkeypatch.chdir(folder)
    for name in ("first.png", "last.png"):
        (tmp_path / name).write_bytes(b"frame")
        (folder / name).write_bytes(b"wrong")
    step = dict(shot(6), start_frame="$first", end_frame="$last")
    plan["steps"] = [dict(op="upload_image", step_id=k, path=k + ".png") for k in ("first", "last")] + [step]
    fake.upload_image.side_effect = [MediaItem(mid, "project", media_type="image") for mid in (A, B)]
    quote = run("--dry-run")["steps"][-1]
    step["expected_quote"] = quote["quote_id"]
    model = next(m for m in fake.list_models.return_value if m.key == quote["model_key"])
    model.credits_by_tier[1] += 1
    run("--resume", ok=False)
    fake.upload_image.assert_not_awaited()
    model.credits_by_tier[1] -= 1
    (tmp_path / "last.png").unlink()
    run("--resume", ok=False)
    fake.upload_image.assert_not_awaited()
    (tmp_path / "last.png").write_bytes(b"frame")
    run("--resume")
    assert [call.args[1] for call in fake.upload_image.await_args_list] == [
        str(tmp_path / name) for name in ("first.png", "last.png")]
    args = fake.generate_video.await_args.kwargs
    assert (args["start_frame"], args["end_frame"], args["max_credits"]) == (A, B, 18)
    assert (args["model"], args["duration_seconds"], args["aspect_ratio"], args["resolution"]) == (
        "omni", 6, "9:16", "720p")
    fake.poll_media = AsyncMock(return_value=[MediaItem("output", "project", status="running")])
    fake.list_models.reset_mock()
    step["expected_quote"] = "changed-after-submission"
    run("--resume")
    fake.list_models.assert_not_awaited()
    assert fake.upload_image.await_count == 2
    fake.generate_video.assert_awaited_once()
    assert fake.poll_media.await_args.args[0] == ["output"]


def test_new_quote_never_replays_completed_still(story):
    plan, fake, run = story
    step = dict(still(), wait=True, download=False)
    plan["steps"] = [step]
    fake.generate_image.return_value = [MediaItem("key", "project", media_type="image", image_url="fake")]
    run("--resume")
    step["expected_quote"] = "later-approval"
    assert run("--resume")["skipped_count"] == 1
    fake.generate_image.assert_awaited_once()


@pytest.mark.parametrize("seconds", [12, 13])
def test_single_frame_video_depends_on_saved_still(story, seconds):
    plan, fake, run = story
    frame = dict(still(), wait=True, download=False)
    video = dict(shot(seconds), start_frame="$key")
    del video["end_frame"]
    plan["steps"] = [frame, video]
    fake.generate_image.return_value = [MediaItem("key", "project", media_type="image", image_url="fake")]
    quotes = run("--dry-run")["steps"]
    for step, row in zip(plan["steps"], quotes):
        step["expected_quote"] = row["quote_id"]
    run("--resume")
    assert fake.generate_image.await_args.kwargs["references"] == [A, B]
    assert fake.generate_video.await_args.kwargs["start_frame"] == "key"
    assert fake.generate_video.await_args.kwargs["end_frame"] is None


def test_missing_end_frame_stops_legacy_plan_before_upload_or_catalog(story, tmp_path):
    plan, fake, run = story
    (tmp_path / "first.png").write_bytes(b"frame")
    plan["steps"] = [
        dict(op="upload_image", step_id="first", path="first.png"),
        dict(op="upload_image", step_id="last", path="last.png"),
        dict(shot(10), start_frame="$first", end_frame="$last"),
    ]
    run("--resume", ok=False)
    fake.list_models.assert_not_awaited()
    fake.upload_image.assert_not_awaited()
    fake.generate_video.assert_not_awaited()
