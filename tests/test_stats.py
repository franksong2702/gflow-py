"""Offline observations through the real SDK methods with mock transport."""

import asyncio
import json
import sqlite3
from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from _stats_support import settled_report
from click.testing import CliRunner

from gflow import _stats
from gflow.cli.main import cli
from gflow.client import FlowClient
from gflow.exceptions import GenerationError, RiskChallengedError, RateLimitedError
from gflow.mcp.server import create_server
from gflow.paths import get_profile_dir
from gflow.types import MediaItem, ModelVariant


@pytest.fixture(autouse=True)
def local(tmp_path, monkeypatch, disable_usage_history):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.setenv("GFLOW_STATS", "1")
    monkeypatch.delenv("GFLOW_MAX_CREDITS", raising=False)


def client(profile="work"):
    c = FlowClient(
        MagicMock(),
        storage_state_path=get_profile_dir(profile) / "fake",
        profile=profile,
    )
    c._cached_model_keys = {"image": {"BELUGA_THINKING_MED"}}
    c._catalog_expires = None
    c._cached_models = [
        ModelVariant(
            "BELUGA_THINKING_MED",
            "x",
            "x",
            "image",
            enabled=True,
            credits_by_tier={1: 5, 2: 10},
        )
    ]
    c.resolve_project_id = AsyncMock(return_value="secret-project")
    c._call_guarded = AsyncMock(return_value=[])
    c._rpc.call = AsyncMock()
    return c


def media(mid, status="completed"):
    return MediaItem(
        mid,
        "secret-project",
        media_type="image",
        status=status,
        prompt="secret-text",
        image_url="secret-link",
    )


def response(monkeypatch, items):
    for name in ("image", "video"):
        monkeypatch.setattr(
            "gflow._client." + name + ".parse_generation_response", lambda raw: items
        )


async def test_async_resume_privacy_and_balance(monkeypatch):
    c = client()
    c._stats_source = "mcp"
    c._rpc.call.side_effect = [[100, 1], [], [94, 1]]
    await c.get_credits()
    response(monkeypatch, [media("secret-id", "running")])
    await c.generate_image(None, "secret-text", wait=False)
    assert settled_report("work")["outcomes"] == {"running": 1}
    assert settled_report("work")["credits"]["difference"] is None
    await c.get_credits()
    await c.get_credits()
    assert c._rpc.call.await_count == 3
    assert c._call_guarded.await_count == 1
    other = client("other")
    response(monkeypatch, [media("secret-id")])
    await other.poll_media(["secret-id"])
    assert settled_report("work")["outcomes"] == {"running": 1}
    again = client()
    await again.poll_media(["secret-id"])
    await again.poll_media(["secret-id"])
    r = settled_report("work")
    assert r["attempts"] == 1 and r["outcomes"] == {"completed": 1}
    assert r["by_source"] == {"mcp": 1} and r["by_model"] == {"3": 1}
    assert r["mean_completed_ms"] >= 0
    credits = r["credits"]
    assert credits["balance_samples"] == 2
    assert credits["observed_net_decrease"] == 6
    assert credits["estimated_in_interval"] == credits["estimated_known"] == 5
    assert credits["difference"] == 1
    db = get_profile_dir("work") / "stats.sqlite3"
    assert db.stat().st_mode & 0o077 == 0
    assert b"secret" not in db.read_bytes()
    assert "secret" not in json.dumps(r)


async def test_wait_partial_and_unpriced(monkeypatch):
    c = client()
    c._cached_models[0].credits_by_tier.clear()
    _stats.event("work", "balance", 20)
    response(monkeypatch, [media("a"), media("b", "failed")])
    with pytest.raises(GenerationError):
        await c.generate_image(None, "test", count=2)
    _stats.event("work", "balance", 25)
    r = settled_report("work")
    assert r["outcomes"] == {"partial": 1}
    assert r["credits"]["observed_net_decrease"] == -5
    assert r["credits"]["unknown_estimates"] == 1
    assert r["credits"]["difference"] is None


@pytest.mark.parametrize(
    "exc,reason",
    [
        (RiskChallengedError, "risk"),
        (RateLimitedError, "rate_limit"),
        (TimeoutError, "timeout"),
    ],
)
async def test_error_preserved(exc, reason):
    c = client()
    failure = exc("secret")
    c._call_guarded.side_effect = failure
    with pytest.raises(exc) as caught:
        await c.generate_image(None, "secret")
    assert caught.value is failure
    r = settled_report("work")
    assert r["reasons"] == {reason: 1}
    assert r["advice"] and "secret" not in json.dumps(r)
    if reason == "timeout":
        assert r["outcomes"] == {"uncertain": 1}


@pytest.mark.parametrize("mode", ["off", "corrupt", "locked", "symlink"])
async def test_storage_fault_never_replays(monkeypatch, mode, tmp_path):
    c = client()
    path = get_profile_dir("work") / "stats.sqlite3"
    db = None
    if mode == "off":
        monkeypatch.setenv("GFLOW_STATS", "0")
    elif mode == "corrupt":
        path.write_bytes(b"broken")
    elif mode == "locked":
        db = sqlite3.connect(path)
        db.execute("BEGIN EXCLUSIVE")
    else:
        path.symlink_to(tmp_path / "secret")
    response(monkeypatch, [media("a")])
    try:
        assert await c.generate_image(None, "test", wait=False) == [media("a")]
        assert c._call_guarded.await_count == 1
        assert _stats.report("work")["status"] == (
            "disabled" if mode == "off" else "unavailable"
        )
        if mode == "off":
            assert not path.exists()
        assert not (tmp_path / "secret").exists()
    finally:
        if db:
            db.close()


async def test_cli_matches_restricted_mcp_without_session():
    assert _stats.report("work")["status"] == "empty"
    assert not (get_profile_dir("work") / "stats.sqlite3").exists()
    _stats.event("work", "resolved_found")
    settled_report("work")
    factory = MagicMock(side_effect=AssertionError("must not open Flow"))
    server = create_server(profile="work", restricted=True, client_factory=factory)
    tool = await server.get_tool("flow_stats")
    data = await tool.fn(period="week")
    result = CliRunner().invoke(
        cli, ["--profile", "work", "--json", "stats", "--period", "week"]
    )
    assert result.exit_code == 0 and json.loads(result.output) == data
    assert data["events"] == {"resolved_found": 1}
    assert date.fromisoformat(data["start"]) == date.today() - timedelta(
        days=date.today().weekday()
    )
    assert (await tool.fn(period="week", offset=1))["events"] == {}
    factory.assert_not_called()


async def test_parallel_context(monkeypatch):
    response(monkeypatch, [media("a")])
    a, b = client(), client()
    a._cached_service_tier = 1
    b._cached_service_tier = 2
    await asyncio.gather(
        a.generate_image(None, "test", wait=False),
        b.generate_image(None, "test", wait=False),
    )
    r = settled_report("work")
    assert r["attempts"] == 2 and r["credits"]["estimated_known"] == 15


async def test_scheduler_recovery_history():
    from gflow.mcp._scheduler import GenerationScheduler
    from gflow.mcp._ratelimit import GenerationRateLimiter

    scheduler = GenerationScheduler(GenerationRateLimiter(), profile="work")
    with pytest.raises(RiskChallengedError):
        with scheduler.mutation():
            raise RiskChallengedError("secret")
    result = CliRunner().invoke(
        cli, ["--profile", "work", "mcp", "resume", "--reason", "risk", "--confirm", "--before-cooldown"]
    )
    assert result.exit_code == 0
    r = settled_report("work")
    assert [e["kind"] for e in r["recent_events"]] == ["paused_risk", "resumed_risk"]
    assert r["attempts"] == 0 and r["advice"]


async def test_rejected_before_dispatch_and_unknown_model():
    c = client()
    with pytest.raises(Exception):
        await c.generate_image(
            None, "secret", model="secret-alias", aspect_ratio="secret"
        )
    c._call_guarded.assert_not_called()
    r = settled_report("work")
    assert r["outcomes"] == {"rejected": 1}
    assert r["by_model"] == {"custom": 1} and not r["credits"]["estimated_known"]
    assert "secret" not in json.dumps(r)


async def test_cli_video_poll_failure_and_recovery(monkeypatch):
    from gflow._proto.models import resolve_video_model_key
    from gflow.cli.main import CliState

    c = client()
    key, _ = resolve_video_model_key("omni", mode="TEXT", duration_seconds=4)
    c._cached_model_keys = {"video": {key}}
    c._cached_models = [
        ModelVariant(key, "v", "v", "video", enabled=True, credits_by_tier={1: 7})
    ]
    monkeypatch.setattr(FlowClient, "from_storage", lambda **kwargs: c)
    cli_client = CliState("work", None, True).make_client()
    response(monkeypatch, [media("secret", "running")])
    await cli_client.generate_video(None, "private", wait=False)
    c._rpc.call.side_effect = RateLimitedError("secret")
    with pytest.raises(RateLimitedError):
        await cli_client.poll_media(["secret"])
    assert settled_report("work")["outcomes"] == {"running": 1}
    response(monkeypatch, [media("secret")])
    await client().poll_media(["secret"])
    r = settled_report("work")
    assert r["by_source"] == {"cli": 1} and r["by_model"] == {"omni": 1}
    assert r["completion_rate"] == 1 and r["events"] == {"rate_limit": 1}
    assert r["recent"][0]["seconds"] == 4 and r["recent"][0]["estimate"] == 7


async def test_locked_stats_does_not_wait_for_worker_or_replay(monkeypatch):
    import time

    c = client()
    response(monkeypatch, [media("a")])
    _stats.event("work", "balance", 20)
    assert settled_report("work")["credits"]["balance_samples"] == 1
    db = sqlite3.connect(get_profile_dir("work") / "stats.sqlite3")
    try:
        db.execute("BEGIN IMMEDIATE")
        before = time.monotonic()
        assert await c.generate_image(None, "test", wait=False) == [media("a")]
        elapsed = time.monotonic() - before
        print(f"locked generation returned in {elapsed:.3f}s")
        assert elapsed < 0.3
        assert _stats.report("work")["pending_writes"] == 1
    finally:
        db.close()
    report = settled_report("work")
    assert report["outcomes"] == {"completed": 1}
    c._call_guarded.assert_awaited_once()


def test_workflow_upgrade_from_v1_is_lazy():
    path = get_profile_dir("work") / "stats.sqlite3"
    db = sqlite3.connect(path)
    try:
        db.executescript(_stats._SCHEMA + "DROP TABLE workflows; PRAGMA user_version=1;")
        db.execute("INSERT INTO events VALUES(?, 'cooldown', NULL)", (_stats.time.time(),))
        db.commit()
        assert _stats.report("work")["workflows"]["mcp"]["observed"] == 0
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        _stats.workflow("work", "k", "mcp", "running", start=True)
        report = settled_report("work")
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3
        assert report["events"] == {"cooldown": 1}
        assert report["workflows"]["mcp"]["incomplete"] == 1
    finally:
        db.close()


async def test_diagnostic_tracks_settlement_without_identifiers(monkeypatch):
    from gflow._observe import guarded_write, quote_checked

    c = client()
    c._stats_source = "mcp"
    _stats.event("work", "session_rotate")
    _stats.event("work", "balance", 987654)
    _stats.event("work", "secret-event")
    guarded_write("work", "request_browser_guarded")  # unrelated upload
    c._call_guarded.side_effect = lambda *a, **kw: guarded_write("work", "guarded_mcp_idle")
    response(monkeypatch, [media("secret-id", "running")])
    token = quote_checked.set(False)
    try:
        await c.generate_image(None, "secret-text", wait=False)
    finally:
        quote_checked.reset(token)
    settled_report("work")
    result = _stats.report("work", diagnostic=True)
    current, upload = result["guarded_writes"]
    assert current["source"] == "mcp" and current["operation"] == "generate_image"
    assert current["session_update"] == "httpx_rotate"
    assert current["mcp_keepalive_scheduled"] is False
    assert current["expected_quote_checked"] is False and current["outcome"] == "running"
    assert upload["outcome"] is upload["expected_quote_checked"] is None
    response(monkeypatch, [media("secret-id")])
    await client().poll_media(["secret-id"])
    settled_report("work")
    factory = MagicMock(side_effect=AssertionError("must not open Flow"))
    server = create_server(profile="work", restricted=True, client_factory=factory)
    data = await (await server.get_tool("flow_stats")).fn(diagnostic=True)
    result = CliRunner().invoke(cli, ["--profile", "work", "stats", "--diagnostic"])
    assert result.exit_code == 0 and json.loads(result.output) == data
    assert data["guarded_writes"][0]["outcome"] == "completed"
    assert all(x not in result.output for x in ("secret", "987654", '"at"', "start", "model", "work"))
    assert _stats.report("other", diagnostic=True)["guarded_writes"] == []
    factory.assert_not_called()


async def test_diagnostic_risk_and_ambiguous_link():
    from gflow._observe import guarded_write, quote_checked

    def reject(*args, **kwargs):
        guarded_write("work", "guarded_mcp_scheduled")
        raise RiskChallengedError("secret")

    c = client()
    c._call_guarded.side_effect = reject
    token = quote_checked.set(True)
    try:
        with pytest.raises(RiskChallengedError):
            await c.generate_image(None, "secret")
    finally:
        quote_checked.reset(token)
    settled_report("work")
    def latest():
        return _stats.report("work", diagnostic=True)["guarded_writes"][0]
    assert latest()["reason"] == "risk" and latest()["expected_quote_checked"] is True
    db = sqlite3.connect(_stats._path("work"))
    try:
        db.execute("UPDATE attempts SET reason='secret', operation='secret'")
        db.commit()
        assert latest()["reason"] is latest()["operation"] is None
        db.execute("INSERT INTO events SELECT at,'guarded_mcp_idle',NULL FROM write_links")
        db.commit()
        assert latest()["outcome"] is latest()["expected_quote_checked"] is None
    finally:
        db.close()


def test_diagnostic_legacy_and_faults(monkeypatch):
    for _ in range(22):
        _stats.event("work", "request_browser_guarded")
    settled_report("work")
    writes = _stats.report("work", diagnostic=True)["guarded_writes"]
    assert len(writes) == 20 and all(r["operation"] is None for r in writes)
    _stats._path("other").parent.mkdir(parents=True, exist_ok=True)
    _stats._path("other").write_bytes(b"secret" * 100)
    result = _stats.report("other", diagnostic=True)
    assert result["status"] == "unavailable" and not result["guarded_writes"]
    monkeypatch.setenv("GFLOW_STATS", "0")
    assert _stats.report("work", diagnostic=True) == {
        "period": "day", "status": "disabled", "guarded_writes": [], "extension_events": []
    }


async def test_uploads_and_generation_have_independent_counts(monkeypatch):
    from gflow._observe import guarded_write

    c = client()
    def dispatch(*args, **kwargs):
        guarded_write("work", "request_browser_guarded", upload_image=True)
        guarded_write("work", "request_browser_guarded", upload_image=True)
        guarded_write("work", "request_browser_guarded")
        return []
    c._call_guarded.side_effect = dispatch
    response(monkeypatch, [media("secret-id")])
    await c.generate_image(None, "secret-text", wait=False)
    report = settled_report("work")
    assert report["attempts"] == 1 and report["events"]["request_browser_guarded"] == 3
    assert report["upload_attempts"] == {"upload_image": 2, "upload_video": 0}
    writes = _stats.report("work", diagnostic=True)["guarded_writes"]
    assert [w["operation"] for w in writes] == ["generate_image", "upload_image", "upload_image"]
    assert [w["outcome"] for w in writes] == ["completed", None, None]


async def test_video_upload_is_separate_from_guarded_image_writes():
    from gflow.exceptions import ValidationError

    c = client()
    c.resolve_project_id = AsyncMock(return_value="private-project")
    c._rpc.upload_video_scotty = AsyncMock(return_value={"mediaId": "private-id", "media": {"projectId": "private-project"}})
    with pytest.raises(ValidationError):
        await c.upload_video(None, b"invalid", file_name="private.mp4", wait=False)
    await c.upload_video(None, b"\x00\x00\x00\x18ftypmp42" + bytes(64), file_name="private.mp4", wait=False)
    report = settled_report("work")
    assert report["attempts"] == 0 and not report["guarded_writes"]
    data = _stats.report("work", diagnostic=True)
    assert data["upload_attempts"] == {"upload_image": 0, "upload_video": 1}
    assert "private" not in json.dumps([data, report])


def test_upload_totals_span_window_without_guessing_old_events():
    from gflow._observe import guarded_write

    for _ in range(22):
        guarded_write("work", "guarded_mcp_idle", upload_image=True)
    guarded_write("work", "request_browser_guarded")
    report = settled_report("work")
    assert report["events"]["request_browser_guarded"] == 23
    data = _stats.report("work", diagnostic=True)
    assert len(data["guarded_writes"]) == 20 and data["upload_attempts"]["upload_image"] == 22
    assert data["guarded_writes"][0]["operation"] is None
    assert data["guarded_writes"][0]["previous_write_age_seconds"] is not None
