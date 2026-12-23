"""Stops that must hold across processes, profiles and unstructured Google block pages."""
import json
import multiprocessing
import os
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from click.testing import CliRunner

from gflow import _pacing, _recaptcha, auth
from gflow._interstitial import BrowserWatch, is_block_body, is_block_url, response_hook
from gflow._file_lock import locked
from gflow._mcp_pause import PauseStore, check_profile, persist_risk
from gflow._rpc import FlowHttpRpc
from gflow.cli.main import cli
from gflow.exceptions import GFlowError, RiskChallengedError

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
    assert not is_block_body(200, '<html><script>x="id=\\"captcha-form\\""</script></html>')
    assert is_block_body(200, BLOCK)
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
    provider._context = MagicMock()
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
    for marker in store._markers("risk"):
        os.utime(marker, (time.time() - 23 * 3600,) * 2)
    refused = CliRunner().invoke(cli, args)
    assert refused.exit_code == 1 and "more hours" in refused.output and store.active() == "risk"
    for marker in store._markers("risk"):
        os.utime(marker, (time.time() - 25 * 3600,) * 2)
    store.record("risk")
    assert CliRunner().invoke(cli, args).exit_code == 1
    for marker in store._markers("risk"):
        os.utime(marker, (time.time() - 25 * 3600,) * 2)
    assert CliRunner().invoke(cli, args).exit_code == 0 and store.active() is None


def test_status_names_the_paused_profile():
    PauseStore("work").record("risk")
    out = json.loads(CliRunner().invoke(cli, ["--json", "-p", "other", "mcp", "status"]).output)
    assert out["paused_by_profile"] == "work" and out["risk_cooldown_remaining_seconds"] > 86000


class Clock:
    """Virtual time shared by claims and sleeps."""

    def __init__(self, monkeypatch):
        self.now, self.waits = 1000.0, []
        claim = _pacing.claim
        monkeypatch.setattr(_pacing, "claim", lambda gap, **kw: claim(gap, clock=lambda: self.now, **kw))
        monkeypatch.setattr(_recaptcha, "asyncio", SimpleNamespace(
            sleep=self.sleep, Lock=_recaptcha.asyncio.Lock, get_running_loop=_recaptcha.asyncio.get_running_loop))

    async def sleep(self, seconds):
        assert seconds > 0 and len(self.waits) < 50, "busy loop"
        self.waits.append(seconds)
        self.now += seconds


def guarded(monkeypatch, tmp_path, clock, name, prepare=0.0, reply=None):
    """A provider with its own session path, as a separate process would have."""
    provider = _recaptcha.RecaptchaTokenProvider(tmp_path / name / "s.json", profile=name)
    (tmp_path / name).mkdir()
    sent = []

    async def page(*args, **kwargs):
        clock.now += prepare
        return provider._page

    async def evaluate(*args):
        sent.append(clock.now)
        return reply or {"status": 200, "text": 'ok'}

    provider._page = SimpleNamespace(evaluate=evaluate)
    provider._ensure_page = page
    provider._mint_unlocked = AsyncMock(return_value="token")
    return provider, sent


async def submit(provider):
    return await provider.call_guarded_rpc("VIDEO_GENERATION", "p", lambda t: ("eb1hJf", [t]))


async def test_slow_browser_start_cannot_shorten_the_real_gap(monkeypatch, tmp_path):
    clock = Clock(monkeypatch)
    monkeypatch.setattr(_recaptcha, "_parse_mutation_response", lambda *a: "done")
    a, sent_a = guarded(monkeypatch, tmp_path, clock, "a")
    b, sent_b = guarded(monkeypatch, tmp_path, clock, "b", prepare=29)
    await submit(a)
    await submit(b)
    await submit(a)
    assert sent_b[0] - sent_a[0] >= 30 and sent_a[1] - sent_b[0] >= 30


async def test_unsaved_spacing_submits_nothing(monkeypatch, tmp_path):
    provider, sent = guarded(monkeypatch, tmp_path, Clock(monkeypatch), "a")
    monkeypatch.setattr(_pacing, "_atomic_write_json", MagicMock(side_effect=PermissionError))
    with pytest.raises(GFlowError) as err:
        await submit(provider)
    assert not sent and err.value.charged == "no" and not err.value.retriable


async def test_block_reply_is_saved_as_risk_after_dispatch(monkeypatch, tmp_path):
    reply = {"status": 429, "text": BLOCK}
    provider, sent = guarded(monkeypatch, tmp_path, Clock(monkeypatch), "a", reply=reply)
    with pytest.raises(RiskChallengedError) as err:
        await submit(provider)
    assert len(sent) == 1 and err.value.charged == "maybe" and PauseStore("a").active() == "risk"


async def test_hidden_cross_origin_block_is_seen_through_browser_events(monkeypatch, tmp_path):
    provider, sent = guarded(monkeypatch, tmp_path, Clock(monkeypatch), "a")
    context = MagicMock()
    provider._watch = BrowserWatch(context, "a")
    seen = context.on.call_args.args[1]

    async def evaluate(*args):
        sent.append(1)
        seen(SimpleNamespace(url=SORRY, resource_type="fetch"))
        raise TypeError("Failed to fetch")

    provider._page.evaluate = evaluate
    with pytest.raises(RiskChallengedError) as err:
        await submit(provider)
    assert len(sent) == 1 and err.value.charged == "maybe" and err.value.next_action == "reconcile"
    assert PauseStore("a").active() == "risk"


async def test_navigation_reads_a_captcha_served_on_the_flow_address():
    url = "https://flow.google.com/project/p"
    page = AsyncMock(url=url)
    page.goto.return_value = MagicMock(url=url, status=429, headers={"content-type": "text/html"},
                                       text=AsyncMock(return_value=BLOCK))
    with pytest.raises(RiskChallengedError):
        await BrowserWatch(MagicMock(), "work").goto(page, url)
    assert PauseStore("work").active() == "risk"


@pytest.mark.parametrize("rpc,charged", [
    ("fZytfe", "maybe"), ("jIps6", "maybe"), ("p0UkFb", "maybe"), ("SPrCad", "maybe"), ("maseQ", "no")])
def test_block_charge_status_covers_every_paid_operation(rpc, charged):
    with pytest.raises(RiskChallengedError) as err:
        _recaptcha._parse_mutation_response(rpc, {"status": 429, "text": BLOCK})
    assert err.value.charged == charged


@pytest.mark.parametrize("kind", ["Text/HTML; charset=utf-8", "text/plain", None])
async def test_block_media_type_variants(kind):
    response = httpx.Response(403, content=BLOCK.encode(), headers={"content-type": kind} if kind else {})
    with pytest.raises(RiskChallengedError):
        await rpc_with(lambda r: response).bootstrap()


async def test_third_party_errors_never_pause_and_media_is_not_read():
    hook = response_hook(lambda: "work")
    await hook(httpx.Response(503, html=BLOCK, request=httpx.Request("GET", "https://example.com/a")))
    media = MagicMock(status_code=200, headers={"content-type": "video/mp4"}, has_redirect_location=False,
                      request=httpx.Request("GET", "https://storage.googleapis.com/a"), aread=AsyncMock())
    await hook(media)
    media.aread.assert_not_awaited()
    assert PauseStore("work").active() is None


async def test_sorry_page_with_its_own_redirect_is_still_a_block():
    response = httpx.Response(302, headers={"location": "https://flow.google.com/"}, request=httpx.Request("GET", SORRY))
    with pytest.raises(RiskChallengedError):
        await response_hook(lambda: "work")(response)


def test_unsaved_risk_still_stops_this_process(monkeypatch):
    monkeypatch.setattr(PauseStore, "record", MagicMock(side_effect=PermissionError))
    error = RiskChallengedError("stop")
    persist_risk("work", error)
    assert error.details["pause_storage_error"]
    for profile in ("work", "other"):
        with pytest.raises(RiskChallengedError):
            check_profile(profile)
    PauseStore("work").clear("risk")
    check_profile("work")


def test_profile_path_that_is_a_file_fails_closed(home):
    (home / "profiles").mkdir()
    (home / "profiles" / "work").write_text("")
    with pytest.raises(GFlowError) as err:
        check_profile("work")
    assert err.value.details["cause"] == "PAUSE_STATE_UNREADABLE"
    check_profile("other")


def test_signal_during_a_clear_survives(monkeypatch):
    store = PauseStore("work")
    store.record("risk")
    for marker in store._markers("risk"):
        os.utime(marker, (1, 1))
    check = store._cooldown

    def interleaved(*args):
        wait = check(*args)
        PauseStore("work").record("risk")
        return wait

    monkeypatch.setattr(store, "_cooldown", interleaved)
    assert store.clear_if_cooled("risk") == (True, 0.0)
    assert store.active() == "risk" and PauseStore("work").cooldown_remaining("risk") > 86000


def test_marker_from_an_older_version_still_pauses_and_clears():
    store = PauseStore("work")
    store.directory.mkdir(parents=True)
    old = store.directory / "mcp-risk.pause"
    old.touch()
    assert PauseStore("other").active() == "risk"
    os.utime(old, (1, 1))
    assert store.clear_if_cooled("risk") == (True, 0.0) and not old.exists()


def test_symlinked_marker_is_replaced_not_followed(home):
    store = PauseStore("work")
    store.directory.mkdir(parents=True)
    target = home / "unrelated"
    target.write_text("keep")
    (store.directory / "mcp-risk.pause").symlink_to(target)
    store.record("risk")
    assert target.read_text() == "keep" and store.cooldown_remaining("risk") > 86000


def test_odd_directories_cannot_own_a_pause(home):
    odd = home / "profiles" / "-odd name"
    odd.mkdir(parents=True)
    (odd / "mcp-risk.pause").touch()
    (home / "profiles" / ".DS_Store").touch()
    assert CliRunner().invoke(cli, ["--json", "-p", "work", "mcp", "status"]).exit_code == 0
    assert PauseStore("work").active() is None


async def test_risk_outranks_other_failures_in_one_poll(monkeypatch, tmp_path):
    from gflow._client import video
    from gflow.client import FlowClient
    from gflow.types import MediaItem

    rpc = MagicMock(call=AsyncMock(), close=AsyncMock())
    client = FlowClient(rpc, profile="work", storage_state_path=tmp_path / "s")
    monkeypatch.setattr(video, "parse_generation_response", lambda raw: [
        MediaItem("a", "p", status="failed", error_message="quota"),
        MediaItem("b", "p", status="failed", error_message="PUBLIC_ERROR_UNUSUAL_ACTIVITY")])
    with pytest.raises(RiskChallengedError):
        await client.poll_media(["a", "b"])
    assert PauseStore("work").active() == "risk"


@pytest.mark.parametrize("content", ["broken", "", '{"at": 1' + "0" * 400 + "}", '{"at": NaN}', '{"at": Infinity}', "[]", '{"at": 9e99}'])
def test_claim_recovers_from_damaged_state(home, content):
    (home / "last-guarded-write.json").write_text(content)
    assert _pacing.claim(30, clock=lambda: 1000) == 30
    assert _pacing.claim(30, clock=lambda: 1010) == 20
    assert _pacing.claim(30, clock=lambda: 1030) == 0


def test_claim_does_not_block_on_a_held_lock(home):
    with locked(home / ".last-guarded-write.lock"):
        begun = time.monotonic()
        assert 0 < _pacing.claim(30) < 1
        assert time.monotonic() - begun < 0.5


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


def test_claim_never_asks_for_a_near_zero_wait():
    assert _pacing.claim(30, clock=lambda: 1000) == 0
    assert _pacing.claim(30, clock=lambda: 1030 - 1e-10) >= 0.05


def test_first_claim_never_waits_for_any_gap(home):
    for step in range(200):
        (home / "last-guarded-write.json").unlink(missing_ok=True)
        assert _pacing.claim(30 + step / 41, clock=lambda: 1798033397.904085) == 0


def watched(monkeypatch, tmp_path, **kw):
    provider, sent = guarded(monkeypatch, tmp_path, Clock(monkeypatch), "a", **kw)
    context = MagicMock()
    provider._watch = BrowserWatch(context, "a")
    return provider, sent, lambda kind="document": context.on.call_args.args[1](
        SimpleNamespace(url=SORRY, resource_type=kind))


async def test_block_seen_while_preparing_sends_nothing(monkeypatch, tmp_path):
    provider, sent, block = watched(monkeypatch, tmp_path)

    async def mint(*args):
        block()
        return "token"

    provider._mint_unlocked = mint
    with pytest.raises(RiskChallengedError) as err:
        await submit(provider)
    assert not sent and err.value.charged == "no" and PauseStore("a").active() == "risk"


async def test_block_seen_beside_a_normal_reply_still_stops_and_frees_the_browser(monkeypatch, tmp_path):
    provider, sent, block = watched(monkeypatch, tmp_path)
    provider._context = context = AsyncMock()

    async def evaluate(*args):
        block("fetch")
        return {"status": 200, "text": "ok"}

    provider._page.evaluate = evaluate
    with pytest.raises(RiskChallengedError) as err:
        await submit(provider)
    assert err.value.charged == "maybe"
    context.close.assert_awaited_once()


def test_blocked_image_request_is_not_an_answer_to_us():
    context = MagicMock()
    watch = BrowserWatch(context, "work")
    context.on.call_args.args[1](SimpleNamespace(url=SORRY, resource_type="image"))
    watch.check()


async def test_unreadable_navigation_body_does_not_hide_the_event():
    context, url = MagicMock(), "https://flow.google.com/"
    page = AsyncMock(url=url)
    watch = BrowserWatch(context, "work")

    async def text():
        context.on.call_args.args[1](SimpleNamespace(url=SORRY, resource_type="document"))
        raise RuntimeError("body gone")

    page.goto.return_value = SimpleNamespace(url=url, status=200, headers={"content-type": "text/html"}, text=text)
    with pytest.raises(RiskChallengedError):
        await watch.goto(page, url)


async def test_losing_the_slot_gives_up_without_sending(monkeypatch, tmp_path):
    clock = Clock(monkeypatch)
    provider, sent = guarded(monkeypatch, tmp_path, clock, "a")
    monkeypatch.setattr(_pacing, "claim", lambda gap, take=True: 5.0 if take else 0.0)

    monkeypatch.setattr(_recaptcha, "time", SimpleNamespace(monotonic=lambda: clock.now))

    async def mint(*args):
        await clock.sleep(10)
        return "token"

    provider._mint_unlocked = mint
    with pytest.raises(GFlowError) as err:
        await submit(provider)
    assert err.value.details["cause"] == "PACING_CONTENTION" and err.value.charged == "no" and not sent


async def test_stuck_slot_lock_has_a_deadline(home, monkeypatch, tmp_path):
    clock = Clock(monkeypatch)
    provider, sent = guarded(monkeypatch, tmp_path, clock, "a")
    monkeypatch.setattr(_recaptcha, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(_recaptcha, "MIN_SLOT_WAIT_SECONDS", 0.0)
    provider._min_mutation_interval = 0.4
    with locked(home / ".last-guarded-write.lock"), pytest.raises(GFlowError) as err:
        await submit(provider)
    assert err.value.details["cause"] == "PACING_CONTENTION" and not sent
    provider._mint_unlocked.assert_not_awaited()


async def test_pause_during_the_wait_stops_before_minting(monkeypatch, tmp_path):
    clock = Clock(monkeypatch)
    provider, sent = guarded(monkeypatch, tmp_path, clock, "a")
    _pacing.claim(30)
    sleep = clock.sleep

    async def paused(seconds):
        PauseStore("other").record("risk")
        await sleep(seconds)

    monkeypatch.setattr(_recaptcha.asyncio, "sleep", paused)
    with pytest.raises(RiskChallengedError):
        await submit(provider)
    provider._mint_unlocked.assert_not_awaited()
    assert not sent


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs POSIX permissions")
def test_readonly_profile_still_stops_other_processes(home):
    store = PauseStore("work")
    store.directory.mkdir(parents=True)
    store.directory.chmod(0o500)
    try:
        error = RiskChallengedError("stop")
        persist_risk("work", error)
        assert "pause_storage_error" not in error.details
        code = "from gflow._mcp_pause import PauseStore; print(PauseStore('other').active())"
        assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True).stdout.strip() == "risk"
        assert store.clear_if_cooled("risk")[1] > 86000 and store.clear("risk")
        assert PauseStore("other").active() is None
    finally:
        store.directory.chmod(0o700)


@pytest.mark.parametrize("status", [200, 401, 429])
def test_named_risk_in_any_matching_frame_wins(status):
    def frame(code, text):
        return ["wrb.fr", "eb1hJf", None, None, None, [code, text], "generic"]

    body = json.dumps([frame(16, "UNAUTHENTICATED"), frame(8, "PUBLIC_ERROR_UNUSUAL_ACTIVITY")])
    with pytest.raises(RiskChallengedError) as err:
        _recaptcha._parse_mutation_response("eb1hJf", {"status": status, "text": body})
    assert err.value.details["public_error_code"] == 49


def test_block_form_variants():
    assert is_block_body(200, "<html><form method=post id='captcha-form'>")
    assert not is_block_body(200, '<html><script>x = \'id="captcha-form"\'</script>')


@pytest.mark.parametrize("message,risk", [
    ("PUBLIC_ERROR_USER_BANNED", True),
    ("denied: unusual_activity.", True),
    ("PUBLIC_ERROR_USER_BANNED-extra", False),
    ("no unusual activity", False),
    (None, False),
])
def test_only_an_exact_name_in_the_status_message_is_risk(message, risk):
    from gflow._frames import named_risk

    assert (named_risk([7, message]) is not None) is risk


def test_risk_text_keeps_its_exact_code_and_does_not_override_a_rate_limit():
    from gflow._rpc import _classify_rpc_error
    from gflow.exceptions import RateLimitedError

    err = _classify_rpc_error("mock", 8, [8, "PUBLIC_ERROR_UNUSUAL_ACTIVITY_TOO_MUCH_TRAFFIC"])
    assert isinstance(err, RiskChallengedError) and err.details["public_error_code"] == 50
    limited = [8, None, [["PublicAitkError", [51]], ["unknown", ["USER_BANNED_EXTRA"]]]]
    assert isinstance(_classify_rpc_error("mock", 8, limited), RateLimitedError)


@pytest.mark.parametrize("form,blocked", [
    ("<form class=a id=captcha-form>", True), ('<form data-id="captcha-form">', False),
    ('<form id="captcha-form-preview">', False), ("<form id=captcha-form-preview>", False),
])
def test_only_the_exact_form_id_counts(form, blocked):
    assert is_block_body(200, form) is blocked


async def test_block_is_saved_the_moment_it_is_seen(monkeypatch, tmp_path):
    provider, sent, block = watched(monkeypatch, tmp_path)
    block()
    assert PauseStore("other").active() == "risk"


@pytest.mark.parametrize("error", [auth.AuthError("signed out"), RuntimeError("timeout")])
@pytest.mark.parametrize("token_only", [False, True])
async def test_block_outranks_a_later_preparation_error(monkeypatch, tmp_path, error, token_only):
    provider, sent, block = watched(monkeypatch, tmp_path)
    provider._context = context = AsyncMock()

    async def page(**kwargs):
        block()
        await provider._close_unlocked()
        raise error

    provider._ensure_page = page
    with pytest.raises(RiskChallengedError) as err:
        await (provider.get_token("VIDEO_GENERATION") if token_only else submit(provider))
    assert err.value.charged == "no" and not sent
    context.close.assert_awaited()


async def test_token_only_call_frees_the_browser_on_risk(monkeypatch, tmp_path):
    provider, sent, block = watched(monkeypatch, tmp_path)
    provider._context = context = AsyncMock()

    async def mint(*args):
        block()
        return "token"

    provider._mint_unlocked = mint
    with pytest.raises(RiskChallengedError):
        await provider.get_token("VIDEO_GENERATION")
    context.close.assert_awaited_once()


async def test_cleared_block_does_not_stop_the_next_call(monkeypatch, tmp_path):
    provider, sent, block = watched(monkeypatch, tmp_path)
    block()
    PauseStore("a").clear("risk")
    with pytest.raises(GFlowError) as err:  # the fake reply is not a real frame
        await submit(provider)
    assert len(sent) == 1 and not isinstance(err.value, RiskChallengedError)


async def test_block_during_session_recovery_is_not_a_plain_failure(tmp_path, monkeypatch):
    context = MagicMock()
    page = AsyncMock(url="https://flow.google.com/")
    page.goto.return_value = None
    context.pages = [page]

    async def evaluate(*args):
        context.on.call_args.args[1](SimpleNamespace(url=SORRY, resource_type="xhr"))

    page.evaluate = evaluate
    monkeypatch.setattr(auth.asyncio, "sleep", AsyncMock())
    with pytest.raises(RiskChallengedError):
        await auth._read_browser_session(context, tmp_path / "s.json", "work")
    assert PauseStore("work").active() == "risk"


@pytest.mark.parametrize("token_only", [False, True])
async def test_block_delivered_while_closing_a_signed_out_page_opens_nothing(monkeypatch, tmp_path, token_only):
    provider, sent, block = watched(monkeypatch, tmp_path)
    del provider._ensure_page  # use the real one
    provider._page = MagicMock(url="https://accounts.google.com/x")
    provider._page.is_closed.return_value = False
    provider._context = SimpleNamespace(close=AsyncMock(side_effect=lambda: block()))
    launched = MagicMock(side_effect=AssertionError("opened a browser"))
    monkeypatch.setattr(_recaptcha, "require_display", launched)
    with pytest.raises(RiskChallengedError):
        await (provider.get_token("VIDEO_GENERATION") if token_only else submit(provider))
    launched.assert_not_called()
    assert not sent


async def test_block_during_page_readiness_mints_no_token(monkeypatch, tmp_path):
    provider, sent, block = watched(monkeypatch, tmp_path)
    page = provider._page = AsyncMock(url="https://flow.google.com/")
    page.goto.return_value = None

    async def evaluate(*args):
        block()
        return {"ok": True, "sk": "k", "at": "a", "bl": "b"}

    page.evaluate = AsyncMock(side_effect=evaluate)
    await_nav = _recaptcha.RecaptchaTokenProvider._navigate_and_wait_gre

    async def ensure(**kwargs):
        await await_nav(provider, "https://flow.google.com/")
        return page

    provider._ensure_page = ensure
    del provider._mint_unlocked
    with pytest.raises(RiskChallengedError):
        await provider.get_token("VIDEO_GENERATION")
    assert not any("grecaptcha.enterprise.ready" in str(c) for c in page.evaluate.await_args_list)


@pytest.mark.parametrize("contested", [False, True])
async def test_only_contention_starts_the_slot_deadline(monkeypatch, tmp_path, contested):
    clock = Clock(monkeypatch)
    provider, sent = guarded(monkeypatch, tmp_path, clock, "a")
    monkeypatch.setattr(_recaptcha, "time", SimpleNamespace(monotonic=lambda: clock.now))
    if contested:
        _pacing.claim(30)

    async def mint(*args):
        clock.now += 1000  # slower than any budget
        return "token"

    provider._mint_unlocked = mint
    with pytest.raises(GFlowError) as err:  # the fake reply is not a real frame
        await submit(provider)
    assert (err.value.details.get("cause") == "PACING_CONTENTION") is contested
    assert len(sent) == (0 if contested else 1)


@pytest.mark.parametrize("saved_elsewhere", [False, True])
async def test_stop_while_the_mouse_moves_requests_no_token(monkeypatch, tmp_path, saved_elsewhere):
    provider, sent, block = watched(monkeypatch, tmp_path)
    del provider._mint_unlocked
    provider._sitekey = "k"
    page = provider._page

    async def move(*args):
        PauseStore("other").record("risk") if saved_elsewhere else block()

    page.mouse = SimpleNamespace(move=move)
    page.evaluate = AsyncMock(return_value="token")
    with pytest.raises(RiskChallengedError):
        await provider.get_token("VIDEO_GENERATION")
    page.evaluate.assert_not_awaited()


async def test_block_read_from_a_page_survives_a_failing_close():
    context = MagicMock()
    page = AsyncMock(url="https://flow.google.com/")
    page.goto.return_value = SimpleNamespace(
        url=page.url, status=200, headers={"content-type": "text/html"}, text=AsyncMock(return_value=BLOCK))
    watch = BrowserWatch(context, "work")
    with pytest.raises(RiskChallengedError), watch.guard():
        try:
            await watch.goto(page, page.url)
        finally:
            raise TimeoutError("close")


def test_older_gflow_sees_the_stop_and_cannot_clear_it_for_us():
    store = PauseStore("work")
    store.record("risk")
    fixed = store.directory / "mcp-risk.pause"  # the only name an older version knows
    fixed.unlink()
    assert store.active() == "risk"
    store.record("risk")
    assert fixed.exists()


def test_similar_words_do_not_hide_an_auth_error():
    from gflow._rpc import _classify_rpc_error

    assert isinstance(_classify_rpc_error("mock", 16, [16, "user_banned-extra"]), auth.AuthError)
