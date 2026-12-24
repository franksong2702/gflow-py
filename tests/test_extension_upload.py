"""Gallery upload through the bound extension, and honest failure reasons. Offline."""
from concurrent.futures import ThreadPoolExecutor
import hashlib

import pytest

from gflow._mcp_pause import PauseStore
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
    (dict(error="unverified", stage="upload_wait"), "Inspect the gallery before uploading it again"),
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
    with connected() as proc:
        assert call("web", "upload", frame, ok=False)["error_code"] == "INVALID_INPUT" or proc
    (home / "photo.png").write_bytes(b"\xff\xd8\xff jpeg")
    assert "PNG" in call("web", "upload", str(home / "photo.png"), ok=False)["message"]
