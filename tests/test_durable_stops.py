"""Stops that must hold across processes, profiles and unstructured Google block pages."""
import json
import multiprocessing
import os
import time
from unittest.mock import AsyncMock

import httpx
import pytest
from click.testing import CliRunner

from gflow import _pacing, _recaptcha, auth
from gflow._interstitial import is_block_body, is_block_url, response_hook
from gflow._mcp_pause import PauseStore, check_profile
from gflow._rpc import FlowHttpRpc
from gflow.cli.main import cli
from gflow.exceptions import RiskChallengedError

SORRY = "https://www.google.com/sorry/index?continue=x"
BLOCK = '<html><form id="captcha-form"></form></html>'


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.delenv("GFLOW_MIN_MUTATION_INTERVAL", raising=False)
    return tmp_path


def rpc_with(handler):
    rpc = FlowHttpRpc(httpx.Cookies())
    rpc._profile = "work"
    hooks = rpc._client.event_hooks
    rpc._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True, event_hooks=hooks)
    return rpc


@pytest.mark.parametrize("url,blocked", [
    (SORRY, True), ("https://google.com/sorry", True), ("https://flow.google.com/project/sorry", False),
    ("https://notgoogle.com/sorry/index", False), ("https://www.google.com/sorrytale", False), ("", False),
])
def test_block_url(url, blocked):
    assert is_block_url(url) is blocked


def test_block_words_in_ordinary_content_are_ignored():
    assert not is_block_body(200, "<html>unusual traffic from your computer network</html>")
    assert not is_block_body(429, ')]}\' ["unusual traffic from your computer network"]')
    assert is_block_body(429, BLOCK)


async def test_redirect_to_block_page_pauses_without_following():
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        return httpx.Response(302, headers={"location": SORRY})

    with pytest.raises(RiskChallengedError):
        await rpc_with(handler).bootstrap()
    assert hosts == ["flow.google.com"]
    assert PauseStore("work").active() == "risk"


@pytest.mark.parametrize("status", [403, 429, 503])
async def test_block_body_is_a_risk_stop_not_auth_or_rate_limit(status):
    with pytest.raises(RiskChallengedError):
        await rpc_with(lambda r: httpx.Response(status, html=BLOCK)).bootstrap()
    assert PauseStore("work").active() == "risk"


@pytest.mark.parametrize("resp", [
    {"status": 200, "text": BLOCK, "url": SORRY}, {"status": 429, "text": BLOCK}, {"status": 403, "text": BLOCK},
])
def test_browser_submission_block_is_uncertain(resp):
    with pytest.raises(RiskChallengedError) as err:
        _recaptcha._parse_mutation_response("eb1hJf", resp)
    assert err.value.charged == "maybe" and err.value.next_action == "reconcile"


async def test_browser_navigation_block_pauses(tmp_path):
    provider = _recaptcha.RecaptchaTokenProvider(tmp_path / "s.json", profile="work")
    provider._page = AsyncMock(url=SORRY)
    with pytest.raises(RiskChallengedError):
        await provider._navigate_and_wait_gre("https://flow.google.com/")
    assert PauseStore("work").active() == "risk"


async def test_block_during_rotation_is_not_swallowed(monkeypatch, tmp_path):
    monkeypatch.setenv("GFLOW_KEEPALIVE", "1")
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"cookies": [{"name": n, "value": "x", "domain": ".google.com"}
                                            for n in auth.REQUIRED_AUTH_COOKIES]}))
    real = httpx.AsyncClient
    monkeypatch.setattr(auth.httpx, "AsyncClient", lambda **kw: real(
        transport=httpx.MockTransport(lambda r: httpx.Response(429, html=BLOCK)), **kw))
    with pytest.raises(RiskChallengedError):
        await auth.rotate_google_cookies(path, profile="work")
    assert PauseStore("work").active() == "risk"


async def test_hook_leaves_ordinary_errors_alone():
    await response_hook(lambda: "work")(httpx.Response(429, text="slow", request=httpx.Request("GET", "https://flow.google.com/")))
    assert PauseStore("work").active() is None


def test_risk_blocks_siblings_and_points_at_the_owner():
    PauseStore("work").record("risk", 49)
    with pytest.raises(RiskChallengedError) as err:
        check_profile("other")
    assert err.value.details["resume_command"].startswith("gflow -p work ")
    PauseStore("work").clear("risk")
    PauseStore("work").record("quota")
    check_profile("other", render=True)


def test_unreadable_sibling_fails_closed(monkeypatch):
    PauseStore("other").record("quota")
    monkeypatch.setattr(os, "listdir", lambda _: (_ for _ in ()).throw(PermissionError()))
    with pytest.raises(Exception) as err:
        check_profile("work")
    assert err.value.details["cause"] == "PAUSE_STATE_UNREADABLE"


def test_resume_needs_cooldown_and_new_signal_restarts_it():
    store = PauseStore("work")
    args = ["-p", "work", "mcp", "resume", "--reason", "risk", "--confirm"]
    store.record("risk")
    os.utime(store._path("risk"), (time.time() - 23 * 3600,) * 2)
    refused = CliRunner().invoke(cli, args)
    assert refused.exit_code == 1 and "more hours" in refused.output and store.active() == "risk"
    os.utime(store._path("risk"), (time.time() - 25 * 3600,) * 2)
    store.record("risk")
    assert CliRunner().invoke(cli, args).exit_code == 1
    os.utime(store._path("risk"), (time.time() - 25 * 3600,) * 2)
    assert CliRunner().invoke(cli, args).exit_code == 0 and store.active() is None


def test_status_names_the_paused_profile():
    PauseStore("work").record("risk")
    out = json.loads(CliRunner().invoke(cli, ["--json", "-p", "other", "mcp", "status"]).output)
    assert out["paused_by_profile"] == "work" and out["risk_cooldown_remaining_seconds"] > 86000


async def test_new_process_waits_for_the_previous_write(monkeypatch, tmp_path):
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        _pacing.claim(0)  # time passes: a zero gap always succeeds and moves the slot
        monkeypatch.setattr(_pacing, "claim", lambda gap: 0.0)

    monkeypatch.setattr(_recaptcha.asyncio, "sleep", sleep)
    for profile in ("work", "other"):  # separate providers stand in for separate processes
        await _recaptcha.RecaptchaTokenProvider(tmp_path / "s.json", profile=profile)._pace_unlocked()
    assert len(waits) == 1 and 29 < waits[0] <= 35


def test_claim_handles_clock_changes_and_damaged_state(home):
    assert _pacing.claim(30, clock=lambda: 1000) == 0
    assert _pacing.claim(30, clock=lambda: 1010) == 20
    assert _pacing.claim(30, clock=lambda: 500) == 30
    assert _pacing.claim(30, clock=lambda: 530) == 0
    (home / "last-guarded-write").write_text("broken")
    assert 0 < _pacing.claim(30) <= 30


def _race(home, start, out):
    os.environ["GFLOW_HOME"] = home
    start.wait()
    out.put(_pacing.claim(30))


def test_only_one_process_gets_the_slot(home):
    ctx = multiprocessing.get_context("spawn")
    start, out = ctx.Event(), ctx.Queue()
    procs = [ctx.Process(target=_race, args=(str(home), start, out)) for _ in range(4)]
    for p in procs:
        p.start()
    start.set()
    got = [out.get(timeout=30) for _ in procs]
    for p in procs:
        p.join()
    assert got.count(0.0) == 1
