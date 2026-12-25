"""Gallery upload through the bound extension, and honest failure reasons. Offline."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import subprocess

import pytest

from gflow import _extension_host as bridge, _pacing, _web_upload
from gflow._mcp_pause import PauseStore
from gflow.exceptions import RiskChallengedError, ValidationError
from test_extension_bridge import PROJECT, call, connected, home, pytestmark, read, send  # noqa: F401

PNG = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + b"x" * 500_000
SHA = hashlib.sha256(PNG).hexdigest()
MEDIA = "20000000-0000-4000-8000-000000000002"


@pytest.fixture
def frame(home):  # noqa: F811
    call("web", "bind", PROJECT)
    path = home / "frame.png"
    path.write_bytes(PNG)
    return str(path)


def answer(proc, **reply):
    msg = read(proc)
    while msg["op"] == "png":
        msg = read(proc)
    assert (msg["op"], msg["action"], msg["sha"], msg["size"]) == ("story", "upload", SHA, len(PNG))
    send(proc, dict(id=msg["id"], **reply))


def test_upload_returns_the_name_used_for_quotes(frame):
    with connected(render=True) as proc, ThreadPoolExecutor(1) as pool:
        future = pool.submit(call, "web", "upload", frame)
        answer(proc, state="found", media=MEDIA)
        assert future.result(6) == dict(asset=f"gf-{SHA[:24]}.png", media_id=MEDIA, submitted=False)


@pytest.mark.parametrize("reply,expected", [
    (dict(error="unverified", stage="upload_zone"), "stopped at upload_zone"),
    (dict(error="unverified", stage="upload_wait"), "No gallery tile was confirmed"),
    (dict(error="unverified", stage="private page text"), "Could not verify the page response"),
    (dict(error="finishing"), "still finishing"),
    (dict(state="found", media="not-an-id"), "not a pause"),
])
def test_upload_failure_is_not_reported_as_a_block(frame, reply, expected):
    with connected(render=True) as proc, ThreadPoolExecutor(1) as pool:
        future = pool.submit(call, "web", "upload", frame, ok=False)
        answer(proc, **reply)
        result = future.result(6)
        assert expected in result["message"] and result["error_code"] == "INVALID_INPUT"
        assert "blocked" not in result["message"] and "private" not in result["message"]
        assert PauseStore("demo").active() is None


def test_upload_risk_still_pauses(frame):
    with connected(render=True) as proc, ThreadPoolExecutor(1) as pool:
        future = pool.submit(call, "web", "upload", frame, ok=False)
        answer(proc, error="risk", stage="upload_wait")
        assert future.result(6)["error_code"] == "RISK_CHALLENGED"
    assert PauseStore("demo").active() == "risk"
    assert call("web", "upload", frame, ok=False)["error_code"] == "RISK_CHALLENGED"


def test_upload_needs_opt_in_and_a_png(frame, home):  # noqa: F811
    with connected():
        assert call("web", "upload", frame, ok=False)["error_code"] == "CHECK_PAUSE_OR_INSTALLATION"
    (home / "photo.png").write_bytes(b"\xff\xd8\xff jpeg")
    with connected_again():
        assert "PNG" in call("web", "upload", str(home / "photo.png"), ok=False)["message"]


def connected_again():
    call("extension", "upgrade", "--allow-generation")
    return connected(render=True, reconnect=True)


def test_unconfirmed_upload_is_looked_up_not_sent_again(frame):
    with connected(render=True) as proc, ThreadPoolExecutor(1) as pool:
        future = pool.submit(call, "web", "upload", frame, ok=False)
        answer(proc, error="unverified", stage="upload_wait")
        future.result(6)
        future = pool.submit(call, "web", "upload", frame)
        msg = read(proc)
        assert msg["action"] == "lookup", "no image data may be sent"
        send(proc, dict(id=msg["id"], state="found", media=MEDIA))
        assert future.result(6)["media_id"] == MEDIA
        # A stop before the drop leaves nothing behind, so the next run uploads.
        future = pool.submit(call, "web", "upload", frame, ok=False)
        answer(proc, error="unverified", stage="upload_zone")
        future.result(6)
        future = pool.submit(call, "web", "upload", frame)
        answer(proc, state="found", media=MEDIA)
        future.result(6)


def test_late_risk_report_pauses_without_a_session(home):  # noqa: F811
    host = Path(call("extension", "install")["directory"]).parent / "host"
    with subprocess.Popen([host, bridge.ORIGIN], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, bufsize=0) as proc:
        send(proc, dict(project=PROJECT, version=bridge.VERSION, risk=True))
        assert proc.wait(timeout=6) == 0
    assert PauseStore("demo").active() == "risk"


@pytest.mark.parametrize("bound,accepted", [(PROJECT, True), (PROJECT[:-1] + "9", False), (None, False)])
def test_automatic_connection_needs_the_bound_project(home, bound, accepted):  # noqa: F811
    if bound:
        call("web", "bind", bound)
    host = Path(call("extension", "install")["directory"]).parent / "host"
    with subprocess.Popen([host, bridge.ORIGIN], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, bufsize=0) as proc:
        send(proc, dict(project=PROJECT, version=bridge.VERSION, auto=True))
        reply = read(proc)
        proc.stdin.close()
        proc.wait(timeout=6)
    assert reply.get("ready") is True if accepted else reply == {"error": "project"}


@pytest.fixture
def waits(monkeypatch):
    """Spacing on, with a clock that moves only while a command waits."""
    monkeypatch.setenv("GFLOW_MIN_MUTATION_INTERVAL", "30")
    slept, claim = [], _pacing.claim

    def sleep(seconds):
        slept.append(seconds)
    monkeypatch.setattr(_pacing.time, "sleep", sleep)
    monkeypatch.setattr(_pacing, "claim", lambda gap, **kw: claim(gap, clock=lambda: 1000 + sum(slept), **kw))
    return slept


def test_upload_waits_for_the_slot_before_the_page_and_then_holds_it(frame, waits, monkeypatch):
    sent = []

    def control(profile, project, action, **kw):
        sent.append((action, sum(waits)))
        return dict(media=MEDIA)
    monkeypatch.setattr(bridge, "control", control)
    _pacing.claim(30)
    _web_upload.upload("demo", PROJECT, Path(frame))
    assert sent[0][0] == "upload" and 30 <= sent[0][1] <= 35
    assert _pacing.claim(30, take=False) == 30


def test_pause_while_waiting_sends_and_marks_nothing(frame, waits, monkeypatch):
    monkeypatch.setattr(bridge, "control", lambda *a, **k: pytest.fail("contacted the page"))
    monkeypatch.setattr(_pacing.time, "sleep", lambda s: PauseStore("demo").record("risk"))
    _pacing.claim(30)
    with pytest.raises(RiskChallengedError):
        _web_upload.upload("demo", PROJECT, Path(frame))
    assert not list(Path(os.environ["GFLOW_HOME"]).rglob("*.upload"))


def test_waiting_for_a_click_leaves_the_slot_to_the_host(home, waits):  # noqa: F811
    _pacing.claim(30)
    _pacing.wait_for_slot(lambda: None, take=False)
    assert sum(waits) == 35, "covers the longest jitter the host can draw"
    _pacing.require_slot(35)
    with pytest.raises(ValidationError):
        _pacing.require_slot(30)
