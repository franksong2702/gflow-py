import asyncio
import json
from threading import Barrier
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from gflow.exceptions import NotFoundError
from gflow.mcp.server import create_server
from gflow.types import MediaItem, ProjectContents

PROJECT = "11111111-2222-3333-4444-555555555555"
OTHER_PROJECT = "11111111-2222-3333-4444-666666666666"
IMAGE = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
VIDEO = "bbbbbbbb-bbbb-cccc-dddd-eeeeeeeeeeee"
OTHER_IMAGE = "cccccccc-bbbb-cccc-dddd-eeeeeeeeeeee"
ARGS = {"name": "Hero-frame_1", "project_id": PROJECT}
ASSET = {**ARGS, "media_id": IMAGE, "kind": "image"}
SIGNED_URL = "https://example.org/file?private=query-value"


def ready(media_id, project_id=PROJECT, *, kind="image"):
    urls = {"image_url": SIGNED_URL} if kind == "image" else {"video_url": SIGNED_URL}
    return MediaItem(media_id, project_id, media_type=kind, prompt="private prompt", **urls)


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    upstream = MagicMock()
    upstream.get_media = AsyncMock(return_value=ready(IMAGE))
    upstream.close = AsyncMock()

    def connect(profile="work", fake=upstream):
        return Client(create_server(profile=profile, client_factory=lambda: fake, restricted=True))

    return upstream, connect


async def test_bind_and_reverify_across_mcp_restart(service, tmp_path):
    upstream, connect = service
    async with connect() as mcp:
        bound = (await mcp.call_tool("flow_asset_bind", ASSET)).structured_content
        assert bound == {**ASSET, "profile": "work", "revision": 1}
        again = (await mcp.call_tool("flow_asset_bind", ASSET)).structured_content
        assert again == bound
    async with connect() as mcp:
        assert (await mcp.call_tool("flow_asset_lookup", ARGS)).structured_content == bound
        upstream.get_media.side_effect = NotFoundError("removed from Flow")
        with pytest.raises(ToolError, match="no longer available") as err:
            await mcp.call_tool("flow_asset_lookup", ARGS)
        assert IMAGE not in str(err.value)
        revision = json.loads(str(err.value))["error"]["details"]["revision"]
        upstream.get_media.side_effect = None
        upstream.get_media.return_value = ready(VIDEO, kind="video")
        new = await mcp.call_tool(
            "flow_asset_bind", {**ASSET, "media_id": VIDEO, "kind": "video", "expected_revision": revision},
        )
        assert new.structured_content["revision"] == 2
        assert (await mcp.call_tool("flow_asset_lookup", ARGS)).structured_content == new.structured_content
    assert [call.args for call in upstream.get_media.await_args_list] == [(IMAGE,)] * 4 + [(VIDEO,)] * 2
    assert not upstream.generate_image.called and not upstream.generate_video.called
    db = tmp_path / "profiles" / "work" / "named_assets.sqlite3"
    assert b"private prompt" not in db.read_bytes() and SIGNED_URL.encode() not in db.read_bytes()


async def test_scope_and_membership_fallback_are_exact(service):
    upstream, connect = service
    upstream.get_media.return_value = ready(IMAGE, None)
    upstream.get_project_contents = AsyncMock(return_value=ProjectContents(PROJECT))
    async with connect() as mcp:
        with pytest.raises(ToolError, match="verify project membership"):
            await mcp.call_tool("flow_asset_bind", ASSET)
        upstream.get_project_contents.return_value = ProjectContents(PROJECT, media=[ready(IMAGE, None)])
        await mcp.call_tool("flow_asset_bind", ASSET)
        with pytest.raises(ToolError, match="No named asset"):
            await mcp.call_tool("flow_asset_lookup", {**ARGS, "project_id": OTHER_PROJECT})
        with pytest.raises(ToolError, match="No named asset"):
            await mcp.call_tool("flow_asset_lookup", {**ARGS, "name": ARGS["name"].lower()})
        upstream.get_project_contents.return_value = ProjectContents(OTHER_PROJECT, media=[ready(IMAGE, None)])
        with pytest.raises(ToolError, match="verify project membership"):
            await mcp.call_tool("flow_asset_lookup", ARGS)
    async with connect("another-profile") as mcp:
        with pytest.raises(ToolError, match="No named asset"):
            await mcp.call_tool("flow_asset_lookup", ARGS)
    assert [call.args for call in upstream.get_project_contents.await_args_list] == [(PROJECT,)] * 3


@pytest.mark.parametrize("media", [
    ready(IMAGE, OTHER_PROJECT),
    ready(VIDEO),
    ready(IMAGE, kind="video"),
    MediaItem(IMAGE, PROJECT, media_type="image", status="running"),
    MediaItem(IMAGE, PROJECT, media_type="image", thumbnail_url=SIGNED_URL),
])
async def test_invalid_upstream_asset_creates_no_binding(service, media):
    upstream, connect = service
    upstream.get_media.return_value = media
    async with connect() as mcp:
        with pytest.raises(ToolError, match="INVALID_INPUT"):
            await mcp.call_tool("flow_asset_bind", ASSET)
        with pytest.raises(ToolError, match="No named asset"):
            await mcp.call_tool("flow_asset_lookup", ARGS)


async def test_invalid_input_never_reads_upstream(service):
    upstream, connect = service
    async with connect() as mcp:
        for bad in (
            {"project_id": "recent-project"}, {"name": "a prompt"}, {"media_id": "/local/movie.mp4"},
            {"expected_revision": 0},
        ):
            with pytest.raises(ToolError, match="INVALID_INPUT"):
                await mcp.call_tool("flow_asset_bind", {**ASSET, **bad})
        with pytest.raises(ToolError):
            await mcp.call_tool("flow_asset_bind", {**ASSET, "expected_revision": True})
    upstream.get_media.assert_not_awaited()


async def test_replacement_uses_one_winning_revision(service):
    upstream, _ = service
    server = create_server(profile="work", client_factory=lambda: upstream)
    bind = (await server.get_tool("flow_asset_bind")).fn
    lookup = (await server.get_tool("flow_asset_lookup")).fn
    await bind(**ASSET)

    def get_media(mid):
        return ready(mid, kind="video" if mid == VIDEO else "image")

    upstream.get_media.side_effect = get_media
    with pytest.raises(ToolError, match="requires expected_revision"):
        await bind(**{**ASSET, "media_id": VIDEO, "kind": "video"})

    # Independent server instances and threads share the same persisted revision.
    another = create_server(profile="work", client_factory=lambda: upstream)
    another_bind = (await another.get_tool("flow_asset_bind")).fn
    both_ready = Barrier(2)

    async def verify_candidate(mid):
        both_ready.wait(timeout=5)
        return get_media(mid)

    upstream.get_media.side_effect = verify_candidate

    def replace(entry_point, media_id, kind):
        return asyncio.run(entry_point(**ARGS, media_id=media_id, kind=kind, expected_revision=1))

    results = await asyncio.gather(
        asyncio.to_thread(replace, bind, VIDEO, "video"),
        asyncio.to_thread(replace, another_bind, OTHER_IMAGE, "image"),
        return_exceptions=True,
    )
    winners = [result for result in results if isinstance(result, dict)]
    losers = [result for result in results if isinstance(result, ToolError)]
    assert len(winners) == len(losers) == 1
    assert "Binding revision changed" in str(losers[0])
    assert winners[0]["revision"] == 2
    upstream.get_media.side_effect = get_media
    assert await lookup(**ARGS) == winners[0]


async def test_profile_identity_survives_filesystem_path_aliases(service, tmp_path):
    upstream, connect = service
    async with connect("work") as mcp:
        await mcp.call_tool("flow_asset_bind", ASSET)
    alias = tmp_path / "profiles" / "Work"
    if not alias.exists():
        alias.symlink_to("work", target_is_directory=True)
    async with connect("Work") as mcp:
        with pytest.raises(ToolError, match="No named asset"):
            await mcp.call_tool("flow_asset_lookup", ARGS)
        upstream.get_media.return_value = ready(OTHER_IMAGE)
        result = await mcp.call_tool("flow_asset_bind", {**ASSET, "media_id": OTHER_IMAGE})
        assert result.structured_content["revision"] == 1
    async with connect("work") as mcp:
        upstream.get_media.return_value = ready(IMAGE)
        result = await mcp.call_tool("flow_asset_lookup", ARGS)
        assert result.structured_content["media_id"] == IMAGE


async def test_same_chinese_name_keeps_project_specific_uuids(service):
    upstream, connect = service
    async with connect() as mcp:
        for project, image in [(PROJECT, IMAGE), (OTHER_PROJECT, OTHER_IMAGE)]:
            upstream.get_media.return_value = ready(image, project)
            await mcp.call_tool("flow_asset_bind", dict(project_id=project, name="主角-正面", media_id=image, kind="image"))
    async with connect() as mcp:
        for project, image in [(PROJECT, IMAGE), (OTHER_PROJECT, OTHER_IMAGE)]:
            upstream.get_media.return_value = ready(image, project)
            found = await mcp.call_tool("flow_asset_lookup", dict(project_id=project, name="主角-正面"))
            assert found.structured_content["media_id"] == image


async def test_invalid_asset_db_reports_local_failure_without_charges(service, tmp_path):
    upstream, connect = service
    path = tmp_path / "profiles" / "work" / "named_assets.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"not an asset database")
    async with connect() as mcp:
        with pytest.raises(ToolError) as exc:
            await mcp.call_tool("flow_asset_lookup", ARGS)
        error = json.loads(str(exc.value))["error"]
        assert error["charged"] == "no" and str(path) not in str(exc.value)
    upstream.get_media.assert_not_called()
