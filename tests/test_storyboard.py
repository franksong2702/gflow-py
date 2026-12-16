"""Offline integrity checks around the per-shot native bridge."""
from uuid import UUID

import pytest

from gflow import _storyboard as story
from gflow._extension_generation import Shot
from gflow.exceptions import GFlowError, ValidationError

PROJECT = str(UUID(int=1))
FRAME = str(UUID(int=2))
VIDEO = str(UUID(int=3))


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "Downloads").mkdir()
    v = dict(duration=3, assets=["x.png"], hashes=["x"], prompt="example", output=str(tmp_path / "x.mp4"))
    b = story.Board("test", PROJECT, "demo", {"x": tmp_path/"input"}, [v])
    b.data.update(uploads={"x": FRAME}, prices=[9], cap=9)
    b.save()
    return b


@pytest.mark.parametrize("reply", [dict(media=FRAME), dict(media=VIDEO, error="risk"), {}, dict(media="wrong")])
def test_unknown_receipt_never_clicks_again(board, monkeypatch, reply):
    task = board.task(0)
    shot = Shot(board.profile, task)

    def exchange():
        shot.reserve(9)
        shot.granted = True
        shot.note_click()
        return dict(clicked=True, **reply)

    assert shot.run(exchange)["status"] == "uncertain"
    monkeypatch.setattr(story.bridge, "request", lambda *a, **kw: pytest.fail("requoted"))
    with pytest.raises(GFlowError) as exc:
        board.advance_checked(0)
    assert exc.value.charged == "maybe" and exc.value.details["shot"] == 1
    assert shot.store.status()["budget"]["estimated_committed"] == 9


def test_wrong_quote_or_changed_price_never_submits(board, monkeypatch):
    monkeypatch.setattr(story.bridge, "generate", lambda *a, **kw: pytest.fail("submitted"))
    for q in [dict(estimated_credits=9), dict(estimated_credits=12, quote_id="id")]:
        monkeypatch.setattr(story.bridge, "request", lambda *a, **kw: q)
        with pytest.raises(ValidationError):
            board.advance_checked(0)
        assert board.data["shots"] == [{}]


def test_upload_loss_only_looks_up(board, monkeypatch):
    board.data["uploads"] = {"x": None}
    calls = []
    monkeypatch.setattr(board, "control", lambda op, **kw: calls.append(op) or dict(media=FRAME))
    board.upload()
    board.upload()
    assert calls == ["lookup"]


def test_original_wrong_id_and_changed_file_not_adopted(board, tmp_path, monkeypatch):
    downloads = tmp_path / "Downloads"
    monkeypatch.setattr(story.time, "sleep", lambda _: None)
    (downloads / (FRAME+".mp4")).write_bytes(b"wrong-id")
    with pytest.raises(ValidationError):
        story.original(VIDEO, 0)
    for prefix in ["x-", "y-"]:
        (downloads / (prefix+VIDEO+".mp4")).write_bytes(b"conflict")
    with pytest.raises(ValidationError):
        story.original(VIDEO, 0)
    assert not (tmp_path / "x.mp4").exists()


def test_inflight_missing_checkpoint_blocks_all_submissions(board, monkeypatch):
    board.data["shots"][0]["intent"] = True
    board.save()
    monkeypatch.setattr(story.bridge, "request", lambda *a, **kw: pytest.fail("requoted"))
    with pytest.raises(GFlowError) as exc:
        board.advance_checked(0)
    assert exc.value.charged == "maybe" and not exc.value.retriable


def test_plan_changes_rejected_before_action(board):
    other = story.Board(board.profile, PROJECT, "demo", {}, [{**board.videos[0], "duration": 6}])
    with pytest.raises(ValidationError, match="Inputs changed"):
        other.load()


def test_untagged_candidate_needs_review_before_unlock(board, monkeypatch, tmp_path):
    shot = Shot(board.profile, board.task(0))

    def exchange():
        shot.reserve(9)
        shot.granted = True
        shot.note_click()
        return dict(clicked=True, media=VIDEO)

    assert shot.run(exchange)["status"] == "uncertain"
    with pytest.raises(GFlowError) as exc:
        board.advance_checked(0)
    assert exc.value.details["candidate"] == VIDEO
    assert story._owner(shot.store)
    source = tmp_path/"original.mp4"
    source.write_bytes(b"fixture")
    monkeypatch.setattr(story, "_verify", lambda p, s: None)
    with pytest.raises(ValidationError):
        story.adopt(board, 1, FRAME, VIDEO, source)
    assert not (tmp_path/"x.mp4").exists()
    assert story.adopt(board, 1, exc.value.details["click_id"], VIDEO, source)["submitted"] is False
    assert not story._owner(shot.store)
    assert (tmp_path/"x.mp4").read_bytes() == b"fixture"
    assert shot.store.status()["budget"]["estimated_committed"] == 9
    board.advance_checked(0)


def test_rejected_before_permit_can_resume(board, monkeypatch):
    monkeypatch.setattr(story.bridge, "request", lambda *a, **kw: dict(estimated_credits=9, quote_id="id"))
    blocked = []

    def reject(*args, **kwargs):
        blocked.append(True)
        raise ValidationError("rejected")

    monkeypatch.setattr(story.bridge, "generate", reject)
    for _ in range(2):
        with pytest.raises(ValidationError, match="rejected"):
            board.advance_checked(0)
        board.load()
        assert board.data["shots"] == [{}]
    assert len(blocked) == 2


def test_null_duration_cannot_turn_a_video_into_an_image(tmp_path):
    step = dict(step_id="clip", op="generate_video", duration=None, start_frame="$a", prompt="fixture",
                download=True, wait=True, output="test.mp4", resolution="720p", model="omni", aspect="9:16", count=1)
    with pytest.raises(ValidationError, match="duration"):
        story._video(step, {"$a": ("x", tmp_path)}, tmp_path, PROJECT)


def test_retry_files_only_reopens_incomplete_transfers(board, tmp_path, monkeypatch):
    raw = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDRsample"
    path = tmp_path / "input.png"
    path.write_bytes(raw)
    sha = story.png_digest(raw)
    board.sources = {sha: path}
    board.data["uploads"] = {sha: None}
    board.data["shots"][0].update(intent=True, since=1)
    board.retry_files = True
    calls = []

    def control(op, **kw):
        calls.append(op)
        if op == "upload":
            assert kw["data"] == raw
            return dict(media=FRAME)
        if op == "watch":
            return dict(state="ready")
        (tmp_path/"Downloads"/(VIDEO+".mp4")).write_bytes(b"sample")
        return dict(state="requested")

    monkeypatch.setattr(story, "_verify", lambda p, sec: None)
    monkeypatch.setattr(board, "control", control)
    board.upload()
    board.download(0, VIDEO)
    board.download(0, VIDEO)
    assert calls == ["upload", "watch", "original"]
