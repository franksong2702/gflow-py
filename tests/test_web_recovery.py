"""Local recovery must never dispatch another click or infer a refund."""

import errno
import os
import stat

import pytest

from gflow import _web_batch as web
from gflow._batch import BatchStore
from gflow._batch_lock import exclusive
from gflow.exceptions import GFlowError, ValidationError
from gflow.paths import _atomic_write_json
from test_web_batch import Fake, tick


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.delenv("GFLOW_MAX_CREDITS", raising=False)
    monkeypatch.setattr(
        web,
        "inspect_media",
        lambda p: dict(kind="video", width=720, height=1280, duration_seconds=10),
    )
    return BatchStore("test", "project", "episode")


def test_resume_conflict_without_replay(store):
    page = Fake()
    tick(page)
    tick(page, True)
    target = store.path.with_suffix(".mp4")
    target.write_bytes(b"foreign")
    for resume in (True, True, False):
        assert tick(page, resume)["steps"][0]["phase"] == "file_conflict"
        assert target.read_bytes() == b"foreign"
    target.unlink()
    assert tick(page)["status"] == "failed"
    assert tick(page, True)["status"] == "completed"
    assert page.calls == ["prepare", "click", "ready", "download"]
    assert not web._pending(store).exists()


@pytest.mark.parametrize("code", [errno.EINVAL, errno.ENOTSUP, errno.EIO])
@pytest.mark.parametrize("directory", [True, False])
def test_sync_failure(tmp_path, monkeypatch, code, directory):
    def sync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) == directory:
            raise OSError(code, "sync")

    monkeypatch.setattr(os, "fsync", sync)
    path = tmp_path / "checkpoint"
    if directory and code != errno.EIO:
        _atomic_write_json(path, {}, durable=True)
        assert path.read_text() == "{}"
    else:
        with pytest.raises(OSError):
            _atomic_write_json(path, {}, durable=True)
        assert path.exists() == directory


@pytest.mark.parametrize("bad", [b"{", b"null", b'["bad","id"]', b"\xff"])
def test_corrupt_guard_preserves_completed_result(store, bad):
    tick(Fake())
    tick(Fake(), True)
    guard = web._pending(store)
    original = guard.read_bytes()
    guard.write_bytes(bad)
    status = tick(Fake(), True)
    assert status["status"] == "completed"
    assert status["guard_warning"] == "restore_project_guard"
    assert guard.read_bytes() == bad
    with pytest.raises(GFlowError):
        tick(Fake(), key="another")
    guard.write_bytes(original)
    assert "guard_warning" not in tick(Fake(), True)
    assert not guard.exists()


@pytest.mark.parametrize("change", [dict(width=1280), dict(duration_seconds=5)])
def test_invalid_artifact_terminal(store, monkeypatch, change):
    tick(Fake())
    tick(Fake(), True)
    page = Fake()
    info = dict(kind="video", width=720, height=1280, duration_seconds=10)
    monkeypatch.setattr(web, "inspect_media", lambda p: {**info, **change})
    for _ in range(2):
        result = tick(page, True)
        assert result["steps"][0]["phase"] == "invalid_artifact"
        assert result["status"] == "failed"
    assert page.calls == ["download"]
    assert not store.path.with_suffix(".mp4").exists()
    assert web._pending(store).exists()


def test_hash_before_probe(store, monkeypatch):
    tick(Fake())
    tick(Fake(), True)
    record = store.load()
    record["steps"][0]["sha256"] = "a" * 64
    store.save(record)
    monkeypatch.setattr(web, "inspect_media", lambda p: pytest.fail("unexpected probe"))
    assert tick(Fake(), True)["status"] == "uncertain"


def test_local_close(store, monkeypatch):
    page = Fake("lost")
    status = tick(page)
    attempt = status["steps"][0]["click_id"]

    def close(revision=1, click=attempt, confirm=True):
        return web.reconcile_web(store, revision, click, confirm=confirm)

    for args in [(0, attempt, True), (1, "other", True), (1, attempt, False)]:
        with pytest.raises(ValidationError):
            close(*args)
    with exclusive(store.path):
        with pytest.raises(GFlowError):
            close()
    with exclusive(store.path.parent / "web-profile"):
        with pytest.raises(GFlowError):
            close()
    store.cancel(1, False)
    with pytest.raises(ValidationError):
        close(2)
    store.cancel(2, True)
    guard = web._pending(store)
    original = guard.read_bytes()
    guard.write_bytes(b"null")
    with pytest.raises(GFlowError):
        close(3)
    guard.write_bytes(original)
    with monkeypatch.context() as m:
        m.setattr(web, "_finish", lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            close(3)
    assert guard.exists()
    with pytest.raises(ValidationError):
        close(3)
    closed = close(4)
    assert closed["revision"] == 4 and closed["budget"] == status["budget"]
    assert not guard.exists()
    assert tick(page, True)["steps"][0]["phase"] == "closed_by_operator"
    assert page.calls == ["prepare", "click"]
    assert tick(Fake(), key="another")["status"] == "running"
    with pytest.raises(GFlowError):
        close(4)
    assert guard.exists()


def test_running_cannot_close(store):
    status = tick(Fake())
    with pytest.raises(ValidationError):
        web.reconcile_web(store, 1, status["steps"][0]["click_id"], confirm=True)
    assert web._pending(store).exists()


@pytest.mark.parametrize("changed", [False, True])
def test_local_probe_retry(store, monkeypatch, changed):
    page = Fake()
    tick(page)
    tick(page, True)
    with monkeypatch.context() as patch:

        def offline(path):
            raise ValidationError("probe unavailable")

        patch.setattr(web, "inspect_media", offline)
        with pytest.raises(GFlowError):
            tick(page, True)
    (partial,) = store.path.parent.glob("*.partial.mp4")
    if changed:
        partial.write_bytes(b"foreign")
    assert tick(page, True)["status"] == ("uncertain" if changed else "completed")
    assert page.calls.count("download") == 1
    assert not partial.exists()


def test_offline_command(store):
    import subprocess
    import sys

    status = tick(Fake("lost"))
    args = [
        sys.executable,
        "-m",
        "gflow._web_reconcile",
        "--profile",
        "test",
        "--project",
        "project",
        "--batch-key",
        "episode",
        "--revision",
        "1",
        "--click-id",
        status["steps"][0]["click_id"],
    ]
    assert subprocess.run(args, capture_output=True).returncode == 2
    assert web._pending(store).exists()
    proc = subprocess.run(
        [*args, "--confirm-reviewed-keep-budget"], check=True, capture_output=True
    )
    assert b"another charge" in proc.stdout
    assert not web._pending(store).exists()
    assert store.status()["budget"] == status["budget"]


@pytest.mark.parametrize("phase", ["invalid_artifact", "inspect_pending"])
def test_review_unusable_artifact(store, monkeypatch, phase):
    tick(Fake())
    tick(Fake(), True)

    def inspect(path):
        if phase == "inspect_pending":
            raise ValidationError("unavailable")
        return dict(kind="video", width=10, height=10, duration_seconds=10)

    monkeypatch.setattr(web, "inspect_media", inspect)
    if phase == "inspect_pending":
        with pytest.raises(GFlowError):
            tick(Fake(), True)
    else:
        tick(Fake(), True)
    status = store.status()
    assert status["steps"][0]["phase"] == phase
    result = web.reconcile_web(store, 1, status["steps"][0]["click_id"], confirm=True)
    assert result["steps"][0]["closed_from"] == phase
    assert result["budget"] == status["budget"]
    assert not web._pending(store).exists()


@pytest.mark.parametrize("invalid", [False, True])
def test_published_probe_failure_is_not_conflict(store, monkeypatch, invalid):
    page = Fake()
    tick(page)
    tick(page, True)
    assert tick(page, True)["status"] == "completed"
    target = store.path.with_suffix(".mp4")
    before = target.read_bytes()
    page.calls.clear()

    def inspect(path):
        if invalid:
            return dict(kind="video", width=1, height=1, duration_seconds=10)
        raise ValidationError("probe missing")

    with monkeypatch.context() as patch:
        patch.setattr(web, "inspect_media", inspect)
        if invalid:
            assert tick(page, True)["steps"][0]["phase"] == "invalid_artifact"
        else:
            with pytest.raises(GFlowError):
                tick(page, True)
            assert store.status()["steps"][0]["phase"] == "inspect_pending"
    assert tick(page, True)["status"] == ("failed" if invalid else "completed")
    assert target.read_bytes() == before and not page.calls


@pytest.mark.parametrize("case", ["valid", "wrong_attempt", "wrong_owner", "corrupt", "input", "cancelled"])
def test_receipt_journal_recovers_only_matching_unfinished_attempt(store, case):
    from test_web_batch import MID, START, END
    from gflow._batch import digest

    status = tick(Fake("lost"))
    attempt = status["steps"][0]["click_id"]
    owner = ["a"*64 if case == "wrong_owner" else store.identity, END if case == "wrong_attempt" else attempt]
    media = START if case == "input" else MID
    checksum = digest([owner, media]) if case != "corrupt" else "x"
    _atomic_write_json(web._pending(store), dict(owner=owner, media=media, checksum=checksum))
    if case == "cancelled":
        store.cancel(1, False)
    if case == "valid":
        with pytest.raises(ValidationError, match="Resume"):
            web.reconcile_web(store, 1, attempt, confirm=True)
    page = Fake()
    tick(page, True)
    assert not page.calls
    row = store.load()["steps"][0]
    assert row["media_ids"] == ([MID] if case == "valid" else [])
    assert store.load()["budget"]["estimated_committed"] == 30


@pytest.mark.parametrize("mime,ext", [("image/jpeg", ".jpg"), ("image/png", ".png")])
def test_original_format_survives_resume(store, monkeypatch, mime, ext):
    from test_web_batch import START, END
    step = dict(step_id="still", op="generate_image", model="3", prompt="fixture",
                aspect_ratio="9:16", refs=[START, END])
    monkeypatch.setattr(web, "inspect_media", lambda path: dict(
        kind="image", width=1530, height=2720, mime_type=mime))
    page = Fake()
    tick(page, step=step)
    tick(page, True, step)
    assert tick(page, True, step)["status"] == "completed"
    assert store.path.with_suffix(ext).exists()
    assert tick(page, True, step)["status"] == "completed"
    assert page.calls.count("download") == page.calls.count("click") == 1


def test_existing_jpeg_is_not_replaced(store, monkeypatch):
    from test_web_batch import START, END
    step = dict(step_id="still", op="generate_image", model="3", prompt="fixture",
                aspect_ratio="9:16", refs=[START, END])
    monkeypatch.setattr(web, "inspect_media", lambda path: dict(
        kind="image", width=1530, height=2720, mime_type="image/jpeg"))
    page = Fake()
    tick(page, step=step)
    tick(page, True, step)
    existing = store.path.with_suffix(".jpg")
    existing.write_bytes(b"other")
    assert tick(page, True, step)["steps"][0]["phase"] == "file_conflict"
    assert existing.read_bytes() == b"other"
    assert not store.path.with_suffix(".png").exists()
