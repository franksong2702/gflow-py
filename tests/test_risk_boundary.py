"""Profile stops must work without network, a browser or telemetry."""

import json
import os
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from _stats_support import settled_report
from click.testing import CliRunner

from gflow import _stats, auth
from gflow._mcp_pause import PauseStore
from gflow._recaptcha import RecaptchaTokenProvider
from gflow.cli.main import cli, CliState
from gflow.client import FlowClient
from gflow.exceptions import RiskChallengedError, ValidationError
from gflow.mcp.server import _ClientManager, create_server
from gflow.paths import get_profile_dir
from gflow.types import MediaItem


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch, disable_usage_history):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.setenv("GFLOW_PROFILE", "other")
    monkeypatch.delenv("GFLOW_HEADED", raising=False)


def run(*args):
    return CliRunner().invoke(cli, ["--json", "-p", "work", *args])


def signal(monkeypatch, code=49):
    c = MagicMock()
    c.__aenter__.return_value = c
    c.generate_image = AsyncMock(
        side_effect=RiskChallengedError("stop", details={"public_error_code": code})
    )
    monkeypatch.setattr(CliState, "make_client", lambda self: c)
    r = run("generate", "image", "test")
    assert r.exit_code == 6, r.output
    assert c.generate_image.await_count == 1
    return json.loads(r.output)["error"]


def test_cli_persists_without_stats_and_blocks_mcp(monkeypatch):
    import asyncio

    factory = MagicMock(side_effect=AssertionError("unexpected session"))
    server = create_server(profile="work", client_factory=factory)
    signal(monkeypatch)
    assert PauseStore("work").active() == "risk"
    assert PauseStore("other").owner("risk") == "work"
    assert _stats.report("work")["status"] == "disabled"
    os.utime(get_profile_dir("work") / "mcp-risk.pause", (1, 1))
    monkeypatch.setattr(CliState, "make_client", lambda self: pytest.fail("replayed"))
    assert run("generate", "video", "test").exit_code == 6
    status = json.loads(run("mcp", "status").output)
    assert status["paused_reason"] == "RISK_CHALLENGED"
    assert not status["automatic_resume"] and status["provider_status"] == "unknown"

    async def inspect():
        return await (await server.get_tool("flow_scheduler_status")).fn()

    assert asyncio.run(inspect())["paused_reason"] == "RISK_CHALLENGED"
    assert run("mcp", "resume", "--reason", "risk").exit_code != 0
    assert run("mcp", "resume", "--reason", "risk", "--confirm").exit_code == 0
    assert asyncio.run(inspect())["paused_reason"] is None
    factory.assert_not_called()


def test_storage_failure_keeps_original_error(monkeypatch):
    def fail(*args):
        raise PermissionError

    monkeypatch.setattr(PauseStore, "record", fail)
    error = signal(monkeypatch)
    assert not error["retriable"]
    assert error["details"]["pause_storage_error"]
    assert error["details"]["public_error_code"] == 49


@pytest.mark.parametrize("code", [49, 50, 76, "private"])
def test_allowlisted_risk_codes_and_no_duplicate_event(monkeypatch, code):
    monkeypatch.setenv("GFLOW_STATS", "1")
    signal(monkeypatch, code)
    assert run("generate", "image", "again").exit_code == 6
    events = settled_report("work")["events"]
    assert events.pop("paused_risk") == 1
    assert events == ({f"public_error_{code}": 1} if type(code) is int else {})


async def test_paused_keepalive_never_opens_session(monkeypatch, tmp_path):
    monkeypatch.setenv("GFLOW_KEEPALIVE", "1")
    monkeypatch.setenv("GFLOW_AUTO_RECOVER", "1")
    factory = MagicMock(side_effect=AssertionError("unexpected session"))
    manager = _ClientManager(factory, profile="work", keepalive_interval=60)
    PauseStore("work").record("risk")
    await manager._run_single_rotation()
    factory.assert_not_called()
    assert manager.renewal_telemetry()["last_rotation_status"] == "paused"
    rotate = AsyncMock()
    monkeypatch.setattr(auth, "rotate_google_cookies", rotate)
    with pytest.raises(RiskChallengedError):
        await auth.recover_google_session(
            profile="work", storage_path=tmp_path / "absent"
        )
    rotate.assert_not_called()


async def test_sdk_rejected_then_stopped(monkeypatch, tmp_path):
    from gflow._observe import observe

    monkeypatch.setenv("GFLOW_STATS", "1")
    client = FlowClient(
        MagicMock(), storage_state_path=tmp_path / "fake", profile="work"
    )
    responses = AsyncMock(
        side_effect=[
            [MediaItem("a", None, image_url="test")],
            RiskChallengedError("stop"),
        ]
    )

    @observe
    async def simulated(self):
        return await responses()

    await simulated(client)
    with pytest.raises(RiskChallengedError):
        await simulated(client)
    with pytest.raises(RiskChallengedError):
        await simulated(client)
    assert responses.await_count == 2
    r = settled_report("work")
    assert r["terminal_attempts"] == 2 and r["completion_rate"] == 0.5


async def test_headless_and_missing_display_fail_before_launch(tmp_path, monkeypatch):
    with pytest.raises(ValidationError, match="Headless"):
        FlowClient(
            MagicMock(), storage_state_path=tmp_path / "fake", headless_recaptcha=True
        )
    monkeypatch.setattr("gflow._recaptcha.sys.platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    provider = RecaptchaTokenProvider(tmp_path / "fake")
    with pytest.raises(ValidationError, match="No display"):
        await provider._ensure_page()
    (tmp_path / "Cookies").touch()
    with pytest.raises(ValidationError, match="No display"):
        await auth._remint_from_browser_profile(tmp_path, tmp_path / "fake", "work")
    assert run("stats").exit_code == 0


@pytest.mark.parametrize("route", ["disk", "rotation", "browser"])
async def test_recovery_paths_are_explicit(monkeypatch, tmp_path, route):
    monkeypatch.setenv("GFLOW_KEEPALIVE", "1")
    monkeypatch.setenv("GFLOW_AUTO_RECOVER", "1")
    monkeypatch.setenv("GFLOW_STATS", "1")
    monkeypatch.setenv("GFLOW_DISABLE_SIBLING_AUTH_SYNC", "1")
    monkeypatch.delenv("GFLOW_DISABLE_HEADLESS_REAUTH", raising=False)
    monkeypatch.delenv("GFLOW_DISABLE_AUTO_RENEW", raising=False)
    path = tmp_path / "fake"
    path.touch()
    jar = httpx.Cookies()
    monkeypatch.setattr(auth, "load_cookies_from_storage", lambda p: jar)
    verify = AsyncMock(side_effect=[route == "disk", True])
    monkeypatch.setattr(auth, "_verify_jar_against_flow", verify)
    monkeypatch.setattr(
        auth,
        "rotate_google_cookies",
        AsyncMock(return_value=jar if route == "rotation" else None),
    )
    remint = AsyncMock(return_value=jar)
    monkeypatch.setattr(auth, "_remint_from_browser_profile", remint)
    assert await auth.recover_google_session(profile="work", storage_path=path) is jar
    assert remint.await_count == int(route == "browser")
    assert settled_report("work")["events"] == {"recovery_" + route: 1}


async def test_recovery_browser_is_headed(monkeypatch, tmp_path):
    monkeypatch.setenv("GFLOW_STATS", "1")
    launcher = MagicMock()
    launcher.chromium.launch_persistent_context = AsyncMock()
    await auth._open_recovery_context(launcher, tmp_path, "work")
    assert (
        launcher.chromium.launch_persistent_context.await_args.kwargs["headless"]
        is False
    )
    assert settled_report("work")["events"] == {"recovery_browser_headed": 1}


def test_cli_headless_rejected_before_client_bootstrap():
    r = run("--headless", "generate", "image", "test")
    assert r.exit_code == 2 and "Headless" in r.output, r.output


async def test_sibling_recovery_route(monkeypatch, tmp_path):
    monkeypatch.setenv("GFLOW_AUTO_RECOVER", "1")
    from pathlib import Path

    monkeypatch.setenv("GFLOW_STATS", "1")
    monkeypatch.delenv("GFLOW_DISABLE_AUTO_RENEW", raising=False)
    monkeypatch.delenv("GFLOW_DISABLE_SIBLING_AUTH_SYNC", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    sibling = tmp_path / ".notebooklm/profiles/work/storage_state.json"
    sibling.parent.mkdir(parents=True)
    sibling.write_text("{}")
    jar = httpx.Cookies()
    monkeypatch.setattr(auth, "load_cookies_from_storage", lambda p: jar)
    monkeypatch.setattr(auth, "_verify_jar_against_flow", AsyncMock(return_value=True))
    monkeypatch.setattr(auth, "rotate_google_cookies", AsyncMock(return_value=jar))
    assert (
        await auth.recover_google_session(
            profile="work", storage_path=tmp_path / "fake"
        )
        is jar
    )
    assert settled_report("work")["events"] == {"recovery_sibling": 1}


async def test_pause_appears_during_preparation(monkeypatch, tmp_path):
    provider = RecaptchaTokenProvider(tmp_path / "fake", profile="work")
    page = MagicMock()
    page.evaluate = AsyncMock()
    monkeypatch.setattr(provider, "_ensure_page", AsyncMock(return_value=page))
    monkeypatch.setattr(provider, "_mint_unlocked", AsyncMock(return_value=None))

    def prepare(token):
        PauseStore("work").record("risk")
        return "test", []

    with pytest.raises(RiskChallengedError):
        await provider.call_guarded_rpc("IMAGE_GENERATION", "p", prepare)
    page.evaluate.assert_not_awaited()
