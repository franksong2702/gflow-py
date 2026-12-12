"""Regression coverage for agent polling without a live Flow session."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gflow.client import FlowClient
from gflow._proto import parse_media_item
from gflow.exceptions import (
    AuthError, GenerationError, NotFoundError, QuotaExceededError, RateLimitedError, RiskChallengedError,
)
from gflow.mcp._jobs import JobStore
from gflow.mcp.server import create_server
from gflow.types import MediaItem


def _client(monkeypatch, summary, detail):
    monkeypatch.setattr("gflow._client.video.parse_generation_response", lambda raw: summary)
    fake = SimpleNamespace(_rpc=SimpleNamespace(call=AsyncMock(return_value=[])), get_media=detail)
    fake._poll_detail = lambda mid, cur: FlowClient._poll_detail(fake, mid, cur)  # bind the real helper
    return fake


@pytest.mark.parametrize("error", [AuthError, QuotaExceededError, RateLimitedError, RiskChallengedError])
@pytest.mark.parametrize("missing", [True, False])
async def test_stop_on_detail_error(monkeypatch, error, missing):
    summary = [] if missing else [MediaItem("m", None, status="running")]
    detail = AsyncMock(side_effect=error("stop"))
    with pytest.raises(error):
        await FlowClient.poll_media(_client(monkeypatch, summary, detail), ["m", "next"])
    detail.assert_awaited_once_with("m")


async def test_temporary_miss_fetches_once(monkeypatch):
    detail = AsyncMock(side_effect=NotFoundError("not indexed yet"))
    rows = await FlowClient.poll_media(_client(monkeypatch, [], detail), ["m"])
    assert rows[0].status == "running"
    detail.assert_awaited_once_with("m")


async def test_detail_failure_is_not_lost(monkeypatch):
    detail = AsyncMock(return_value=MediaItem("m", None, status="failed", error_message="unusual_activity"))
    client = _client(monkeypatch, [MediaItem("m", None, status="running")], detail)
    with pytest.raises(RiskChallengedError) as err:
        await FlowClient.poll_media(client, ["m"])
    assert err.value.details["settled_media_ids"] == ["m"]


@pytest.mark.parametrize("item", [
    MediaItem("m", None, status="running", thumbnail_url="preview"),
    MediaItem("m", None, status="running", video_url="unfinished"),
    MediaItem("m", None, media_type="video", image_url="poster"),
    MediaItem("m", None, thumbnail_url="preview"),
])
def test_preview_is_not_a_download(item):
    assert item.to_dict()["download_url"] is None
    assert item.to_dict()["thumbnail_url"] == item.thumbnail_url


async def test_mcp_waits_for_all_assets(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "home"))
    preview = MediaItem("b", None, status="running", thumbnail_url="preview")
    first = MediaItem("a", None, video_url="first")
    last = MediaItem("b", None, video_url="last")

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        poll_media = AsyncMock(side_effect=[[first, preview], [first], [first, last]])

    server = create_server(client_factory=Client, job_store=JobStore(tmp_path / "jobs.json"))
    poll = (await server.get_tool("flow_poll_media")).fn
    for expected in ["running", "running", "completed"]:
        result = await poll(media_ids=["a", "b"], wait=False)
        assert result["status"] == expected


@pytest.mark.parametrize("hydrate", [False, True])
async def test_mixed_outcomes_split_completed_and_failed_ids(monkeypatch, hydrate):
    done = MediaItem("good", "proj", image_url="ready")
    failed = MediaItem("bad", "proj", status="failed")
    summary = [done, MediaItem("bad", "proj", status="running") if hydrate else failed]
    client = _client(monkeypatch, summary, AsyncMock(return_value=failed))

    with pytest.raises(GenerationError) as err:
        await FlowClient.poll_media(client, ["good", "bad"])
    assert err.value.details["completed_media_ids"] == ["good"]
    assert err.value.details["failed_media_ids"] == ["bad"]
    assert set(err.value.details["settled_media_ids"]) == {"good", "bad"}


def test_get_media_image_project_slot():
    # Sanitized projection of a 2026-12-12 live GET_MEDIA image. Only the first
    # three field types and outer array layout are retained. No asset data.
    entry = ["media", "project", "workflow", None, None, [], []]
    item = parse_media_item(entry)
    assert item is not None and item.project_id == "project" and item.id == "media"
