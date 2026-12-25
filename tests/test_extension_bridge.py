"""Offline bridge tests: disposable HOME, real Python host, stubbed Chrome pipe."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import select
import struct
import subprocess
import sys
import tempfile
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from gflow import _daily_budget, _pacing
from gflow import _extension_host as bridge
from gflow.cli import extension
from gflow.cli.main import cli
from gflow._batch import BatchStore
from gflow._extension_generation import Shot
from gflow._mcp_pause import PauseStore
from gflow._web_batch import _pending
from gflow.exceptions import GFlowError, ValidationError

PROJECT = "10000000-0000-4000-8000-000000000001"
pytestmark = pytest.mark.skipif(sys.platform not in ("linux", "darwin"), reason="POSIX bridge")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))

    monkeypatch.delenv("GFLOW_STORAGE_STATE", raising=False)
    assert extension._registration().is_relative_to(tmp_path)
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        monkeypatch.setenv("GFLOW_HOME", folder)
        _daily_budget.update(10_000)
        yield tmp_path


def call(*args, ok=True):
    res = CliRunner().invoke(cli, ["-p", "demo", "--json", *args])
    assert (res.exit_code == 0) == ok, (res.output, res.exception)
    return json.loads(res.output)


def send(p, data):
    body = json.dumps(data).encode()
    p.stdin.write(struct.pack("=I", len(body)) + body)
    p.stdin.flush()


def read(p):
    assert select.select([p.stdout], [], [], 6)[0]
    header = p.stdout.read(4)
    assert header, p.stderr.read()
    size, = struct.unpack("=I", header)
    buf = bytearray()
    while len(buf) < size:
        chunk = p.stdout.read(size - len(buf))
        assert chunk
        buf.extend(chunk)
    return json.loads(buf)


@contextmanager
def connected(reason=None, render=False, reconnect=False):
    installed = call("extension", "upgrade" if reconnect else "install")
    if render:
        call("extension", "upgrade", "--allow-generation")
    host = Path(installed["directory"]).parent / "host"
    with subprocess.Popen([host, bridge.ORIGIN], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, bufsize=0) as proc:
        try:
            send(proc, dict(project=PROJECT, version=bridge.VERSION))
            label = "本地保护已开启，未查询 Google 状态" if reason == "RISK_CHALLENGED" else reason
            assert read(proc) == dict(ready=True, version=bridge.VERSION, paused_reason=label, **({"generation": True} if render else {}))
            yield proc
        finally:
            proc.stdin.close()
            proc.wait(timeout=6)


def test_install_upgrade_and_wrong_extension(home):
    result = call("extension", "install")
    folder = Path(result["directory"])
    spec = json.loads(extension._registration().read_text())
    manifest = json.loads((folder / "manifest.json").read_text())
    assert manifest["version"] == bridge.VERSION
    assert set(manifest["permissions"]) == {"activeTab", "nativeMessaging", "scripting"}
    assert manifest["host_permissions"] == ["https://flow.google.com/*"]
    assert not set(manifest) & {"optional_host_permissions", "externally_connectable", "content_scripts"}
    digest = hashlib.sha256(base64.b64decode(manifest["key"])).hexdigest()[:32]
    origin = "chrome-extension://" + "".join(chr(97 + int(c, 16)) for c in digest) + "/"
    assert spec["allowed_origins"] == [origin] == [bridge.ORIGIN]
    assert subprocess.run([spec["path"], "chrome-extension://other/"], timeout=6).returncode != 0
    call("extension", "install", ok=False)
    assert call("extension", "doctor")["installed"]
    assert not call("extension", "doctor")["connected"]
    (folder / "worker.js").write_text("outdated")
    assert not call("extension", "doctor")["installed"]
    call("extension", "upgrade")
    assert call("extension", "doctor")["installed"]
    with pytest.raises(ValidationError):
        extension.setup("other", "upgrade")


def test_existing_registration_not_replaced(home):
    path = extension._registration()
    path.parent.mkdir(parents=True)
    path.write_text("{}")
    for action in ("install", "upgrade"):
        call("extension", action, ok=False)
        assert path.read_text() == "{}"


def test_real_host_quote_then_disconnect(home):
    with connected() as proc, ThreadPoolExecutor(1) as pool:
        assert call("extension", "doctor")["connected"]
        for profile, project in [("other", PROJECT), ("demo", PROJECT.replace("1", "2"))]:
            with pytest.raises(ValidationError):
                bridge.request(profile, project, ["ref"])
        for duration, price, names in [(None, 0, ["a", "b"]), (13, 48, ["a"]), (10, 30, ["a", "b"])]:
            args = ["web-quote", "--extension", PROJECT]
            for n in names:
                args.extend(["--asset", n])
            if duration:
                args.extend(["--duration", str(duration)])
            result = pool.submit(call, *args)
            req = read(proc)
            assert req["op"] == "quote" and req["assets"] == names
            assert req["kind"] == ("image" if duration is None else "video")
            assert ("duration" in req) == (duration is not None)
            assert req.get("duration") == duration
            send(proc, {"id": req["id"], "credits": price})
            data = result.result(timeout=5)
            assert data["estimated_credits"] == price and data["submitted"] is False
            assert data["source"] == "flow_web_extension"
    assert not bridge.address().exists()
    call("web-quote", "--extension", PROJECT, "--asset", "a", ok=False)


def test_risk_persisted_and_no_next_request(home):
    with connected() as proc, ThreadPoolExecutor(1) as pool:
        result = pool.submit(call, "web-quote", "--extension", PROJECT, "--asset", "a", ok=False)
        req = read(proc)
        send(proc, {"id": req["id"], "error": "risk"})
        assert result.result(timeout=5)["error_code"] == "RISK_CHALLENGED"
        assert PauseStore("demo").active() == "risk"
        assert call("web-quote", "--extension", PROJECT, "--asset", "a", ok=False)["error_code"] == "RISK_CHALLENGED"


def test_no_unmatched_reply_or_wrong_type(home):
    with connected() as proc, ThreadPoolExecutor(1) as pool:
        for bad in (True, -1, "30", None):
            future = pool.submit(bridge.request, "demo", PROJECT, ["a"])
            req = read(proc)
            send(proc, {"id": req["id"], "credits": bad})
            with pytest.raises(ValidationError):
                future.result(timeout=4)
        future = pool.submit(bridge.request, "demo", PROJECT, ["a"])
        read(proc)
        send(proc, {"id": "stale", "credits": 0})
        with pytest.raises(ValidationError):
            future.result(timeout=4)


def test_long_socket_path(home, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(home / ("z" * 110)))
    with pytest.raises(ValidationError):
        extension.setup("demo", "install")


def test_pause_after_connect_blocks_direct_socket_request(home):
    import socket

    with connected() as proc:
        PauseStore("demo").record("risk")
        task = dict(profile="demo", op="quote", project=PROJECT, assets=["a"])
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(3)
            client.connect(str(bridge.address()))
            client.sendall(json.dumps(task).encode() + b"\n")
            assert json.loads(client.recv(1024)) == {"error": "risk"}
        assert read(proc)["paused_reason"] == "本地保护已开启，未查询 Google 状态"
        assert proc.poll() is None
        assert call("extension", "doctor")["connected"]
        assert not select.select([proc.stdout], [], [], 0.1)[0]


def test_paused_attach_resume_and_pause_on_same_connection(home):
    store = PauseStore("demo")
    store.record("risk")
    with connected("RISK_CHALLENGED") as proc, ThreadPoolExecutor(1) as pool:
        status = call("extension", "doctor")
        assert status["connected"] and not status["quote_enabled"]
        assert status["paused_reason"] == "RISK_CHALLENGED"
        assert call("web-quote", "--extension", PROJECT, "--asset", "a", ok=False)["error_code"] == "RISK_CHALLENGED"
        assert not select.select([proc.stdout], [], [], 0.1)[0]
        store.clear("risk")
        assert read(proc)["paused_reason"] is None
        assert call("extension", "doctor")["quote_enabled"]
        future = pool.submit(bridge.request, "demo", PROJECT, ["a"])
        req = read(proc)
        assert req["op"] == "quote"
        send(proc, {"id": req["id"], "credits": 18})
        assert future.result(timeout=4)["estimated_credits"] == 18
        store.record("risk")
        assert read(proc)["paused_reason"] == "本地保护已开启，未查询 Google 状态"
        assert not call("extension", "doctor")["quote_enabled"]
        assert store.active() == "risk"


def test_pause_before_next_page_action_cancels_inflight(home):
    from gflow.exceptions import RiskChallengedError

    with connected() as proc, ThreadPoolExecutor(1) as pool:
        result = pool.submit(bridge.request, "demo", PROJECT, ["a"])
        token = read(proc)["id"]
        send(proc, dict(id=token, op="check"))
        assert read(proc) == dict(id=token, op="permit")
        PauseStore("demo").record("risk")
        send(proc, dict(id=token, op="check"))
        assert read(proc)["paused_reason"] == "本地保护已开启，未查询 Google 状态"
        assert read(proc) == dict(op="cancel", id=token)
        with pytest.raises(RiskChallengedError):
            result.result(timeout=3)
        assert call("extension", "doctor")["connected"]


def test_local_client_disappears_and_bridge_survives(home):
    import socket

    with connected() as proc:
        for payload in (b"", b"not-json\n", b"[]\n"):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.connect(str(bridge.address()))
                conn.sendall(payload)
            assert bridge.request("demo")["connected"]
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.connect(str(bridge.address()))
            conn.sendall(json.dumps(dict(profile="demo", op="quote", project=PROJECT, assets=["a"])).encode()+b"\n")
            token = read(proc)["id"]
        assert read(proc) == dict(id=token, op="cancel")
        send(proc, dict(id=token, error="risk"))
        assert read(proc)["paused_reason"] == "本地保护已开启，未查询 Google 状态"
        assert bridge.request("demo")["connected"]


def test_quote_timeout_does_not_kill_connection(home):
    with connected() as proc, ThreadPoolExecutor(1) as pool:
        result = pool.submit(bridge.request, "demo", PROJECT, ["a"])
        token = read(proc)["id"]
        with pytest.raises(ValidationError, match="page timed out"):
            result.result(timeout=28)
        assert read(proc) == dict(id=token, op="cancel")
        assert bridge.request("demo")["connected"]
        result = pool.submit(bridge.request, "demo", PROJECT, ["b"])
        new = read(proc)["id"]
        assert new != token
        send(proc, dict(id=token, credits=99))
        send(proc, dict(id=token, op="check"))
        send(proc, dict(id=new, op="check"))
        assert read(proc) == dict(id=new, op="permit")
        send(proc, dict(id=new, credits=8))
        assert result.result(timeout=3)["estimated_credits"] == 8


def test_quota_only_does_not_block_non_render_quotes(home):
    PauseStore("demo").record("quota")
    with connected():
        assert call("extension", "doctor")["quote_enabled"]


def test_invalid_profile_not_reported_as_busy(home):
    result = subprocess.run([sys.executable, "-I", "-m", "gflow._extension_host", "../bad", bridge.ORIGIN],
                            input=b"", capture_output=True, timeout=5)
    assert result.returncode == 1
    assert json.loads(result.stdout[4:]) == {"error": "profile"}


def test_previous_script_still_running_has_specific_error(home):
    with connected() as proc, ThreadPoolExecutor(1) as pool:
        result = pool.submit(bridge.request, "demo", PROJECT, ["a"])
        req = read(proc)
        send(proc, dict(id=req["id"], error="finishing"))
        with pytest.raises(ValidationError, match="still finishing"):
            result.result(timeout=3)
        assert bridge.request("demo")["connected"]


def test_project_check_before_resume_is_local_and_private(home):
    from gflow.paths import save_context

    store = PauseStore("demo")
    store.record("risk")
    with connected("RISK_CHALLENGED") as proc:
        for expected, match in [(PROJECT.replace("1", "2"), False), (PROJECT, True)]:
            save_context({"project_id": expected}, "demo")
            status = call("extension", "doctor")
            assert status["connected"] and status["project_matches"] is match
            assert status["provider_status"] == "unknown" and not status["quote_enabled"]
            assert PROJECT not in json.dumps(status) and expected not in json.dumps(status)
            assert store.active() == "risk"
            assert not select.select([proc.stdout], [], [], 0.1)[0]
        for command in (["extension", "doctor"], ["mcp", "status"]):
            result = CliRunner().invoke(cli, ["-p", "demo", *command])
            assert result.exit_code == 0
            assert "RISK_CHALLENGED" not in result.output and "Local" in result.output


def test_inspect_current_project_then_quote_without_replacing_saved_context(home):
    from gflow.paths import load_context, save_context

    other = PROJECT.replace("1", "2")
    save_context({"project_id": other}, "demo")
    with connected() as proc, ThreadPoolExecutor(1) as pool:
        assert call("extension", "doctor")["project_matches"] is False
        result = pool.submit(call, "extension", "inspect")
        msg = read(proc)
        assert msg["op"] == "inspect" and msg["project"] == PROJECT
        send(proc, dict(id=msg["id"], names=["a", "b"], secret="never return"))
        inventory = result.result(timeout=4)
        assert inventory["project"] == PROJECT and inventory["assets"] == ["a", "b"]
        assert not inventory["submitted"] and "secret" not in inventory
        result = pool.submit(bridge.request, "demo", inventory["project"], inventory["assets"])
        msg = read(proc)
        assert msg["op"] == "quote" and msg["assets"] == ["a", "b"]
        send(proc, dict(id=msg["id"], error="unverified", stage="picker"))
        with pytest.raises(ValidationError, match="picker"):
            result.result(timeout=4)
        assert load_context("demo")["project_id"] == other


def test_paused_inspection_is_not_forwarded(home):
    PauseStore("demo").record("risk")
    with connected("RISK_CHALLENGED") as proc:
        assert call("extension", "inspect", ok=False)["error_code"] == "RISK_CHALLENGED"
        assert not select.select([proc.stdout], [], [], 0.1)[0]


@pytest.mark.parametrize("names", [["same", "same"], ["bad\nname"], ["a"*101], [12], "wrong"])
def test_invalid_inspection_is_refused(names):
    assert bridge._inventory({"names": names}, PROJECT) == {"error": "unverified"}


SHOT = dict(assets=["a.png"], key="shot", prompt="private fixture", confirm=True, credits=30, cap=30, duration=10)


def issue_quote(proc, assets=None, duration=10, credits=30):
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(bridge.request, "demo", PROJECT, assets or SHOT["assets"], duration)
        msg = read(proc)
        assert msg["op"] == "quote"
        send(proc, dict(id=msg["id"], credits=credits, mediaIds=[PROJECT]))
        result = future.result(5)
        assert result["asset_identity"] == "gallery_id" and PROJECT not in json.dumps(result)
        return result["quote_id"]


def _last_write():
    return Path(os.environ["GFLOW_HOME"], "last-guarded-write.json")


def _start(pool, proc, **changes):
    quote = issue_quote(proc)
    return pool.submit(bridge.generate, "demo", PROJECT, quote_id=quote, **{**SHOT, **changes})


def _nothing_recorded(key="shot"):
    store = BatchStore("demo", PROJECT, key)
    return not store.load() and not _pending(store).exists() and _daily_budget.status()["spent_today"] == 0


def test_click_is_refused_while_another_write_holds_the_slot(home, monkeypatch):
    with connected(render=True) as proc, ThreadPoolExecutor(1) as pool:
        # Chrome started this host with an interval of 0. The caller's own setting must win.
        monkeypatch.setenv("GFLOW_MIN_MUTATION_INTERVAL", "30")
        quote = issue_quote(proc)
        assert _pacing.claim(30) == 0  # an SDK, CLI or MCP write
        with pytest.raises(ValidationError) as err:
            bridge.generate("demo", PROJECT, quote_id=quote, **SHOT)
        assert err.value.charged == "no" and err.value.next_action == "wait" and not err.value.retriable
        assert err.value.details["cause"] == "PACING" and 25 <= err.value.details["wait_seconds"] <= 38
        assert _nothing_recorded() and not select.select([proc.stdout], [], [], 0)[0]
        # The page was never contacted, so the same quote still works once the slot is free.
        _last_write().write_text('{"at": 0}')
        future = pool.submit(bridge.generate, "demo", PROJECT, quote_id=quote, **SHOT)
        token = read(proc)["id"]
        send(proc, dict(op="commit", id=token, credits=30))
        assert read(proc)["op"] == "commit_permit"
        assert _pacing.claim(30, take=False) > 25, "the SDK path must see this click"
        send(proc, dict(id=token, clicked=True))
        assert future.result(5)["click_reported"]


def test_slot_taken_while_the_page_is_prepared_refuses_the_permit(home, monkeypatch):
    with connected(render=True) as proc, ThreadPoolExecutor(1) as pool:
        monkeypatch.setenv("GFLOW_MIN_MUTATION_INTERVAL", "30")
        future = _start(pool, proc)
        token = read(proc)["id"]
        assert _pacing.claim(30) == 0
        send(proc, dict(op="commit", id=token, credits=30))
        assert read(proc) == dict(op="cancel", id=token)
        with pytest.raises(ValidationError) as err:
            future.result(5)
        assert err.value.details["cause"] == "PACING" and err.value.charged == "no"
        assert _nothing_recorded()


def test_second_click_inside_the_gap_is_refused(home, monkeypatch):
    with connected(render=True) as proc, ThreadPoolExecutor(1) as pool:
        monkeypatch.setenv("GFLOW_MIN_MUTATION_INTERVAL", "30")
        future = _start(pool, proc)
        token = read(proc)["id"]
        send(proc, dict(op="commit", id=token, credits=30))
        assert read(proc)["op"] == "commit_permit"
        send(proc, dict(id=token, clicked=True))
        future.result(5)
        store = BatchStore("demo", PROJECT, "shot")
        _pending(store).unlink()  # stands in for the operator's review
        first = store.load()
        first.update(cancelled=True)
        store.save(first)
        monkeypatch.setattr("gflow._extension_generation.check_new_batch", lambda *a: None)
        with pytest.raises(ValidationError) as err:
            _start(pool, proc, key="next").result(5)
        assert err.value.details["cause"] == "PACING"
        assert not BatchStore("demo", PROJECT, "next").load() and _daily_budget.status()["spent_today"] == 30


def test_failed_slot_write_never_authorizes(home, monkeypatch):
    shot = Shot("demo", dict(SHOT, project=PROJECT, interval=30))
    monkeypatch.setattr(_pacing, "_atomic_write_json", MagicMock(side_effect=PermissionError))
    with pytest.raises(GFlowError) as err:
        shot.reserve(30)
    assert err.value.charged == "no" and not shot.reserved and _nothing_recorded()


@pytest.mark.parametrize("sent", [None, -1, "0", True, float("nan"), float("inf")])
def test_unusable_interval_falls_back_to_the_host_setting(home, monkeypatch, sent):
    monkeypatch.delenv("GFLOW_MIN_MUTATION_INTERVAL")
    assert 30 <= Shot("demo", dict(SHOT, project=PROJECT, interval=sent)).gap <= 35


def test_disabled_even_with_ambient_env(home, monkeypatch):
    monkeypatch.setenv("GFLOW_EXTENSION_GENERATE", "1")
    with connected():
        with pytest.raises(ValidationError, match="opted"):
            bridge.generate("demo", PROJECT, **SHOT)
    call("extension", "upgrade", "--allow-generation")
    assert call("extension", "doctor")["generation_opt_in"]
    call("extension", "upgrade")
    assert not call("extension", "doctor")["generation_opt_in"]


@pytest.mark.parametrize("outcome", ["clicked", "lost", "price", "pause", "risk", "notice", "stopped", "killed", "late_pause"])
def test_generate_once(home, outcome):
    from gflow._batch import BatchStore
    from gflow.exceptions import GFlowError
    store = BatchStore("demo", PROJECT, "shot")
    with connected(render=True) as proc, ThreadPoolExecutor(1) as pool:
        for override in [dict(cap=29), dict(confirm=False)]:
            with pytest.raises(ValidationError):
                bridge.generate("demo", PROJECT, **{**SHOT, **override})
        future = pool.submit(bridge.generate, "demo", PROJECT, quote_id=issue_quote(proc), **SHOT)
        job = read(proc)
        assert job["op"] == "generate" and job["expectedIds"] == [PROJECT]
        token = job["id"]
        if outcome == "pause":
            PauseStore("demo").record("risk")
        send(proc, dict(op="commit", id=token, credits=31 if outcome == "price" else 30))
        if outcome in ("price", "pause"):
            with pytest.raises(GFlowError):
                future.result(5)
            assert not store.load()
            assert read(proc).get("op") != "commit_permit"
            return
        assert read(proc) == dict(op="commit_permit", id=token)
        assert store.status()["status"] == "uncertain"
        assert store.status()["budget"]["estimated_committed"] == 30
        assert SHOT["prompt"] not in store.path.read_text()
        if outcome in ("killed", "late_pause"):
            if outcome == "killed":
                proc.kill()
                proc.wait(timeout=5)
            else:
                PauseStore("demo").record("quota")
                assert read(proc)["op"] == "cancel"
            with pytest.raises(GFlowError) as err:
                future.result(5)
            assert err.value.charged == "maybe"
            assert store.status()["status"] == "uncertain"
            assert store.status()["budget"]["estimated_committed"] == 30
            return
        if outcome in ("clicked", "risk"):
            send(proc, dict(id=token, op="dispatched", clicked=True))
            send(proc, dict(id=token, op="check"))
            assert read(proc)["op"] == "permit"
            assert store.status()["steps"][0]["click_reported"]
        send(proc, dict(id=token, clicked=True) if outcome == "clicked" else
             dict(id=token, clicked=outcome not in ("lost", "stopped"), stopped_before_click=outcome == "stopped",
                  error="risk" if outcome == "risk" else "unverified"))
        if outcome == "risk":
            with pytest.raises(GFlowError) as err:
                future.result(5)
            assert err.value.charged == "maybe"
            assert store.status()["steps"][0]["click_reported"]
            assert PauseStore("demo").active() == "risk"
            return
        result = future.result(5)
        assert result["click_reported"] == (outcome in ("clicked", "notice"))
        assert result["stopped_before_click"] == (outcome == "stopped")
        assert result["charged"] == "maybe" and not result["retriable"]
        assert bridge.generate("demo", PROJECT, **SHOT)["reused"]
        for override in [dict(key="other"), dict(prompt="changed")]:
            with pytest.raises(ValidationError):
                bridge.generate("demo", PROJECT, **{**SHOT, **override})
        assert not select.select([proc.stdout], [], [], 0)[0]


def test_generate_cli(home):
    args = ["-p", "demo", "--json", "extension", "generate", PROJECT, "--asset", "x.png",
            "--key", "shot", "--expected-credits", "0", "--max-credits", "0", "--confirm"]
    with connected(render=True) as proc, ThreadPoolExecutor(1) as pool:
        args.extend(["--quote-id", issue_quote(proc, ["x.png"], None, 0)])
        future = pool.submit(CliRunner().invoke, cli, args, input="fixture\n")
        job = read(proc)
        assert job["prompt"] == "fixture"
        send(proc, dict(op="commit", id=job["id"], credits=0))
        assert read(proc)["op"] == "commit_permit"
        send(proc, dict(id=job["id"], clicked=True))
        result = future.result(5)
        assert result.exit_code == 0 and "fixture" not in result.output
    PauseStore("demo").record("risk")
    assert call("extension", "status", PROJECT, "--key", "shot")["click_reported"]


@pytest.mark.parametrize("permitted", [False, True])
def test_client_disconnect_during_generation(home, permitted):
    import socket
    from gflow._batch import BatchStore
    from gflow._web_batch import reconcile_web
    with connected(render=True) as proc:
        quote_id = issue_quote(proc)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.connect(str(bridge.address()))
            task = dict(SHOT, profile="demo", project=PROJECT, op="generate", quote_id=quote_id)
            client.sendall(json.dumps(task).encode() + b"\n")
            job = read(proc)
            if permitted:
                send(proc, dict(op="commit", id=job["id"], credits=30))
                assert read(proc)["op"] == "commit_permit"
        assert read(proc) == dict(op="cancel", id=job["id"])
        store = BatchStore("demo", PROJECT, "shot")
        if not permitted:
            assert store.load() is None
            return
        result = bridge.generate("demo", PROJECT, **SHOT)
        assert result["reused"] and not result["click_reported"]
        closed = reconcile_web(store, result["revision"], result["click_id"], confirm=True)
        assert closed["budget"]["estimated_committed"] == 30
        assert bridge.generate("demo", PROJECT, **SHOT)["phase"] == "closed_by_operator"
        assert not select.select([proc.stdout], [], [], 0)[0]


@pytest.mark.parametrize("task,waits", [
    (dict(op="story", action="results"), True), (dict(op="story", action="watch"), True),
    (dict(op="story", action="find"), True), (dict(op="story", action="upload"), False),
    (dict(op="story", action="editor-download"), False), (dict(op="generate"), False), (dict(op="quote"), False),
])
def test_only_read_only_requests_wait_for_the_local_lock(home, monkeypatch, task, waits):
    from gflow import _batch_lock

    naps = []
    monkeypatch.setattr(_batch_lock.time, "sleep", naps.append)
    monkeypatch.setattr(bridge, "BUSY_WAIT", 0.05)
    lock = bridge.address().with_name("quote-request")
    with _batch_lock.exclusive(lock), pytest.raises(GFlowError, match="not sent") as err:
        bridge._request(task)
    assert bool(naps) == waits
    assert err.value.charged == "no" and err.value.next_action == "wait"


@pytest.mark.parametrize("reason", ["risk", "quota"])
def test_host_rechecks_pause_even_for_direct_generation(home, reason):
    from gflow.exceptions import GFlowError

    PauseStore("demo").record(reason)
    with connected("RISK_CHALLENGED" if reason == "risk" else None, render=True) as proc:
        with pytest.raises(GFlowError):
            bridge._request(dict(SHOT, profile="demo", project=PROJECT, op="generate"))
        assert not select.select([proc.stdout], [], [], 0)[0]


def test_failed_initial_checkpoint_never_authorizes(home, monkeypatch):
    from gflow._extension_generation import Shot

    shot = Shot("demo", dict(SHOT, project=PROJECT))

    def fail(*args, **kwargs):
        raise OSError("fixture disk full")

    monkeypatch.setattr(shot.store, "save", fail)
    with pytest.raises(OSError):
        shot.run(lambda: shot.reserve(30))
    assert not shot.reserved and not shot.granted and not shot.store.load()


def test_broken_cancel_pipe_does_not_mask_challenge(home, monkeypatch):
    from gflow.exceptions import RiskChallengedError

    def broken(message):
        assert message["op"] == "cancel"
        raise BrokenPipeError

    monkeypatch.setattr(bridge.select, "select", lambda *args: ([sys.stdin], [], []))
    monkeypatch.setattr(bridge, "_native_read", lambda: {"error": "risk"})
    monkeypatch.setattr(bridge, "_send", broken)
    with pytest.raises(RiskChallengedError):
        bridge._wait_reply(object(), "demo", "token", lambda: None)


def test_quote_scope_expiry_and_single_use(home, monkeypatch):
    with connected(render=True) as proc, ThreadPoolExecutor(1) as pool:
        old = issue_quote(proc)
        current = issue_quote(proc)
        for change in [dict(quote_id=old), dict(duration=9), dict(assets=["b.png"]), dict(credits=29)]:
            with pytest.raises(ValidationError, match="quote_id"):
                bridge.generate("demo", PROJECT, **{**SHOT, "quote_id": current, **change})
        future = pool.submit(bridge.generate, "demo", PROJECT, quote_id=current, **SHOT)
        msg = read(proc)
        send(proc, dict(id=msg["id"], error="unverified", stage="tile"))
        with pytest.raises(ValidationError, match="tile"):
            future.result(5)
        with pytest.raises(ValidationError, match="quote_id"):
            bridge.generate("demo", PROJECT, quote_id=current, **SHOT)
        expired = issue_quote(proc)
    with connected(render=True, reconnect=True) as proc:
        with pytest.raises(ValidationError, match="quote_id"):
            bridge.generate("demo", PROJECT, quote_id=expired, **SHOT)
    monkeypatch.setattr(bridge, "_QUOTE", dict(id=expired, expires=0))
    monkeypatch.setenv("GFLOW_EXTENSION_GENERATE", "1")
    assert bridge._generate(dict(SHOT, project=PROJECT, quote_id=expired), "demo", PROJECT, None,
                            lambda: None)["step"] == "quote_id"


@pytest.mark.parametrize("interrupted", [True, False])
def test_guard_missing_only_before_permit(home, monkeypatch, interrupted):
    from gflow import _extension_generation as mod
    from gflow._web_batch import reconcile_web, _pending
    from gflow.exceptions import GFlowError

    shot = mod.Shot("demo", dict(SHOT, project=PROJECT))
    if interrupted:
        def fail(*args, **kwargs):
            raise OSError("fixture disk full")
        monkeypatch.setattr(mod, "_atomic_write_json", fail)
        with pytest.raises(OSError):
            shot.run(lambda: shot.reserve(30))
        assert not shot.granted
    else:
        shot.reserve(30)
        _pending(shot.store).unlink()
    state = shot.status(True)
    args = (shot.store, state["revision"], state["click_id"])
    if interrupted:
        assert reconcile_web(*args, confirm=True)["steps"][0]["phase"] == "closed_by_operator"
        assert shot.run(lambda: pytest.fail("replay"))["next_action"] == "stop"
    else:
        with pytest.raises(GFlowError, match="Missing or different"):
            reconcile_web(*args, confirm=True)


@pytest.mark.parametrize("ids", [None, [], ["bad"], [PROJECT, PROJECT]])
def test_unbound_quote_never_authorizes(home, ids):
    with connected(render=True) as proc, ThreadPoolExecutor(1) as pool:
        future = pool.submit(bridge.request, "demo", PROJECT, ["a.png", "b.png"], 10)
        msg = read(proc)
        send(proc, dict(id=msg["id"], credits=30, mediaIds=ids))
        info = future.result(5)
        assert info["asset_identity"] == "thumbnail_only" and "quote_id" not in info
        with pytest.raises(ValidationError, match="quote_id"):
            bridge.generate("demo", PROJECT, **{**SHOT, "assets": ["a.png", "b.png"]})


def test_quote_expired_before_reservation(home):
    from gflow._extension_generation import Shot

    shot = Shot("demo", dict(SHOT, project=PROJECT))
    shot.quote_deadline = 0
    with pytest.raises(ValidationError, match="expired"):
        shot.run(lambda: shot.reserve(30))
    assert not shot.store.load() and not shot.granted


def test_connection_survives_idle_and_active_time_until_chrome_closes(home, monkeypatch):
    """Advance only the host clock. Exercise real local ping and pause handling."""
    import socket
    from types import SimpleNamespace

    clock = 0
    messages = []
    replies = []
    times = iter([901, 1802, 86400, 86401])
    pending = []
    server = SimpleNamespace(accept=lambda: (pending.pop(), None))

    def poll(*_):
        nonlocal clock
        clock = next(times)
        if clock == 901:
            bridge._QUOTE.update(expires=clock + bridge.QUOTE_TTL)
            return [], [], []  # Idle past the old cutoff, no page operation.
        if clock == 86401:
            return [sys.stdin], [], []
        if clock == 86400:
            PauseStore("demo").record("risk")
        reader, writer = socket.socketpair()
        replies.append(reader)
        pending.append(writer)
        reader.sendall(json.dumps(dict(op="ping", profile="demo", expected_project=PROJECT)).encode() + b"\n")
        return [server], [], []

    def disconnect():
        raise EOFError

    monkeypatch.setattr(bridge, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(bridge, "select", SimpleNamespace(select=poll))
    monkeypatch.setattr(bridge, "_send", messages.append)
    monkeypatch.setattr(bridge, "_native_read", disconnect)
    try:
        bridge._serve(server, "demo", PROJECT)
        assert clock == 86401 and not bridge._QUOTE
        assert len(replies) == 2 and not pending
        assert [bridge._line(r)["paused_reason"] for r in replies] == [None, "RISK_CHALLENGED"]
        assert len(messages) == 2 and all(m.get("ready") for m in messages)
    finally:
        for sock in replies + pending:
            sock.close()


@pytest.mark.parametrize("entry", ["extension", "web"])
def test_storyboard_six_shot_resume(home, monkeypatch, entry):
    """Real CLI, native host, PNG framing and filesystem. Only Chrome and codec are inert."""
    from gflow import _storyboard as board
    from uuid import UUID

    steps, frames = [], {}
    downloads = home / "Downloads"
    downloads.mkdir()
    for i, (seconds, refs) in enumerate(zip([6, 4, 3, 4, 3, 3], ["ab", "bc", "cd", "d", "d", "c"])):
        for name in refs:
            if name not in frames:
                data = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + name.encode()*900000
                (home / (name+".png")).write_bytes(data)
                frames[name] = data
                steps.append(dict(step_id=name, op="upload_image", path=name+".png"))
        steps.append(dict(op="generate_video", step_id=f"s{i}", duration=seconds, prompt=f"inert {i}",
                          model="omni", aspect="9:16", resolution="720p", count=1, wait=True, download=True,
                          output=f"{i}.mp4", start_frame="$"+refs[0], **({"end_frame":"$"+refs[1]} if len(refs)>1 else {})))
    plan = home / "plan.json"
    plan.write_text(json.dumps(dict(project_id=PROJECT, steps=steps)))
    if entry == "web":
        call("web", "bind", PROJECT)
    args = [entry, "storyboard", str(plan), "--key", "six"]
    assert call(*args)["frames"] == [2, 2, 2, 1, 1, 1]
    ids, clicks, originals = {}, [], []
    monkeypatch.setattr(board, "_verify", lambda p, sec: str(UUID(p.read_text())))
    with connected(render=True) as p, ThreadPoolExecutor(1) as pool:
        def job():
            if not select.select([p.stdout], [], [], 4)[0] and future.done():
                pytest.fail(str(future.result()))
            msg = read(p)
            assert msg.get("id"), msg
            return msg

        def quote():
            msg = job()
            assert msg["op"] == "quote"
            send(p, dict(id=msg["id"], credits=msg["duration"]*3, mediaIds=[ids[n] for n in msg["assets"]]))

        future = pool.submit(call, *args, "--prepare", "--tag-prompts")
        for i, data in enumerate(frames.values()):
            buf = bytearray()
            msg = job()
            while msg["op"] == "png":
                assert msg["offset"] == len(buf)
                buf.extend(base64.b64decode(msg["data"]))
                msg = job()
            assert msg["action"] == "upload" and data == buf and msg["size"] == len(data)
            assert msg["sha"] == hashlib.sha256(data).hexdigest()
            mid = str(UUID(int=i+1))
            ids["gf-"+msg["sha"][:24]+".png"] = mid
            send(p, dict(id=msg["id"], state="found", media=mid))
        for _ in range(6):
            quote()
        reviewed = future.result(5)
        assert reviewed["prices"] == [18, 12, 9, 12, 9, 9]
        args += ["--confirm", reviewed["approval"], "--max-credits"]
        call(*args, "68", ok=False)
        import time
        settled = []
        activity = home/"activity.json"
        history = []
        balance = 100
        for i in range(6):
            if i:
                call(*args, "69", ok=False)
            future = pool.submit(call, *args, "69", *settled, ok=i != 4)
            quote()
            msg = job()
            assert msg["track"] and msg["prompt"].startswith(f"inert {i}\n[Shot ID: ")
            token, media = msg["id"], str(UUID(int=100+i))
            send(p, dict(id=token, op="commit", credits=msg["credits"]))
            assert read(p)["op"] == "commit_permit"
            clicks.append(i)
            send(p, dict(id=token, clicked=True, media=media))
            watch = job()
            assert watch["action"] == "watch" and watch["media"] == media
            if i == 4:
                send(p, dict(id=watch["id"], error="unverified"))
                future.result(5)
                call(*args, "70", ok=False)
                future = pool.submit(call, *args, "69", *settled)
                watch = job()
                assert watch["action"] == "watch" and watch["media"] == media
            send(p, dict(id=watch["id"], media=media, state="ready"))
            msg = job()
            assert msg["action"] == "original" and msg["media"] == media
            originals.append(i)
            (downloads / (media+".mp4")).write_text(media)
            send(p, dict(id=msg["id"], media=media, state="requested"))
            result = future.result(5)
            assert result["status"] == "verify_billing" and result["verified"] == i+1
            assert result["estimated_committed"] == sum(reviewed["prices"][:i+1])
            assert not select.select([p.stdout], [], [], 0)[0]
            stamp = time.time_ns() // 1_000_000
            cost = reviewed["prices"][i]
            data = board.Board("demo", PROJECT, "six", *board.parse(plan)[1:])
            data.load()
            history.append({"from":data.data["shots"][i]["dispatch_ms"], "until":stamp,
                            "before":balance, "after":balance-cost,
                            "entries":[dict(time=stamp, category="Google Flow", amount=-cost)]})
            balance -= cost
            activity.write_text(json.dumps(dict(schema="gflow.activity/1", observations=history)))
            settled = ["--activity", str(activity)]
            assert call(entry, "story-check", str(plan), "--key", "six", *settled)["matched"] == i+1
    assert clicks == originals == list(range(6))
    status = [entry, "story-status", str(plan), "--key", "six"]
    if entry == "web":
        assert call(*args, "69", ok=False)["error_code"] == "CONNECT_FLOW_QUOTE"
        snapshot = call(*status)
        assert snapshot["state"] == "files_verified" and snapshot["reserved_total"] == 69
        assert snapshot["activity_matches"] == 6 and snapshot["submitted"] is False
    else:
        assert call(*args, "69")["estimated_committed"] == 69
    assert [(home / f"{i}.mp4").read_text() for i in range(6)] == [str(UUID(int=100+i)) for i in range(6)]
    (home / "4.mp4").write_text("foreign")
    call(*status, ok=False)
    call(*args, "69", ok=False)
    assert (home / "4.mp4").read_text() == "foreign"


def test_web_binding(home, monkeypatch):
    assert call("web", "doctor", ok=False)["error_code"] == "WEB_TARGET_NOT_BOUND"
    assert call("web", "bind", PROJECT)["submitted"] is False
    assert call("web", "bind", PROJECT)["bound"]
    assert (
        call("web", "bind", PROJECT[:-1] + "9", ok=False)["error_code"]
        == "WEB_TARGET_ALREADY_BOUND"
    )
    monkeypatch.setenv("GFLOW_PROFILE", "other")
    assert call("web", "doctor", ok=False)["error_code"] == "WRONG_CHROME_PROFILE"
    monkeypatch.delenv("GFLOW_PROFILE")
    assert call("web", "doctor")["extension_version"] == bridge.VERSION
    assert call("web", "inspect", ok=False)["error_code"] == "CONNECT_FLOW_QUOTE"


def test_bound_web_handoff(home, monkeypatch):
    import os

    monkeypatch.setenv("GFLOW_STATS", "0")
    tmp = home
    target = Path(os.environ["GFLOW_HOME"]).resolve() / "web-target.json"

    def cfg(project=PROJECT):
        target.write_text(
            json.dumps(dict(profile="demo", home=str(target.parent), project=project))
        )

    def run(*args, ok=True, alias=False):
        exe = Path(sys.executable).with_name("gflow-web" if alias else "gflow")
        command = [exe] if alias else [exe, "web"]
        r = subprocess.run(
            [*command, *args],
            capture_output=True,
            text=True,
            input="offline fixture\n",
            timeout=10,
        )
        assert (r.returncode == 0) == ok, (r.stdout, r.stderr)
        return json.loads(r.stdout)

    cfg()
    (tmp / "a.png").write_bytes(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDRtest")
    plan = tmp / "plan.json"
    plan.write_text(
        json.dumps(
            {
                "project_id": PROJECT,
                "steps": [
                    dict(step_id="a", op="upload_image", path="a.png"),
                    dict(
                        op="generate_video",
                        step_id="b",
                        duration=3,
                        prompt="test clip",
                        model="omni",
                        aspect="9:16",
                        resolution="720p",
                        count=1,
                        wait=True,
                        download=True,
                        output="clip.mp4",
                        start_frame="$a",
                    ),
                ],
            }
        )
    )
    status = ["story-status", str(plan), "--key", "handoff"]
    assert run(*status)["state"] == "review_plan"
    cfg("10000000-0000-4000-8000-000000000099")
    assert run(*status, ok=False)["error_code"] == "WRONG_CHROME_PROJECT"
    cfg()
    with ThreadPoolExecutor(1) as pool, connected(render=True) as proc:
        assert run("doctor")["submit_configured"]
        probe = pool.submit(run, "story-ready")
        message = read(proc)
        assert message["action"] == "billing-check"
        send(proc, dict(id=message["id"], state="readable", ignored="hidden"))
        assert probe.result()["submitted"] is False
        cfg("10000000-0000-4000-8000-000000000099")
        assert run("inspect", ok=False)["error_code"] == "WRONG_CHROME_PROJECT"
        cfg()
        PauseStore("demo").record("risk")
        assert run("inspect", ok=False)["error_code"] == "RISK_CHALLENGED"
        assert run(*status)["state"] == "stop"
        PauseStore("demo").clear("risk")
        params = ["--asset", "fixture.png", "--duration", "10"]
        f = pool.submit(run, "quote", *params)
        job = read(proc)
        while job.get("ready"):
            job = read(proc)
        assert job["op"] == "quote" and job["duration"] == 10
        send(proc, dict(id=job["id"], credits=30, mediaIds=[PROJECT]))
        q = f.result()
        assert q["submitted"] is False and q["asset_identity"] == "gallery_id"
        args = [
            "generate",
            *params,
            "--key",
            "demo",
            "--confirm",
            "--quote-id",
            q["quote_id"],
            "--expected-credits",
            "30",
            "--max-credits",
        ]
        assert run(*args, "31", ok=False)["error_code"] == "SET_EXACT_APPROVED_CAP"
        f = pool.submit(run, *args, "30", alias=True)
        j = read(proc)
        assert (
            j["op"] == "generate"
            and j["expectedIds"] == [PROJECT]
            and j["prompt"] == "offline fixture"
        )
        send(proc, dict(id=j["id"], op="commit", credits=30))
        assert read(proc)["op"] == "commit_permit"
        send(proc, dict(id=j["id"], clicked=True))
        assert f.result()["charged"] == "maybe"
        assert (
            run(*args, "30", ok=False)["error_code"] == "CHECK_STATUS_BEFORE_GENERATING"
        )
        assert not select.select([proc.stdout], [], [], 0)[0]
    assert run("status", "--key", "demo", alias=True)["click_reported"]
    assert run(*status)["project_pending"] and run(*status)["state"] == "stop"


def test_disconnected_client_does_not_exclude_next_before_accept(home, monkeypatch):
    """macOS counts a disconnected peer until the host accepts it."""
    import socket

    def queued(server, profile, project):
        with socket.socket(socket.AF_UNIX) as abandoned:
            abandoned.connect(str(bridge.address()))
        with socket.socket(socket.AF_UNIX) as current:
            current.settimeout(2)
            current.connect(str(bridge.address()))
            current.sendall(b'{"profile":"demo","op":"status"}\n')
            server.settimeout(2)
            with server.accept()[0] as first:
                assert first.recv(1) == b""
            with server.accept()[0] as second:
                second.settimeout(2)
                assert bridge._line(second)["profile"] == profile

    monkeypatch.setattr(sys, "argv", ["host", "demo", bridge.ORIGIN])
    monkeypatch.setattr(bridge, "_native_read", lambda: dict(project=PROJECT, version=bridge.VERSION))
    monkeypatch.setattr(bridge, "_serve", queued)
    assert bridge.main() == 0


def test_production_cleanup_binds_nonce_and_accepts_only_cleared(home):
    with connected(render=True) as proc, ThreadPoolExecutor(1) as pool:
        nonce = "c" * 32
        for state in ("baseline", "cleared"):
            future = pool.submit(bridge.control, "demo", PROJECT, "billing-cancel", nonce=nonce)
            msg = read(proc)
            assert msg["op"] == "story" and msg["action"] == "billing-cancel" and msg["nonce"] == nonce
            send(proc, dict(id=msg["id"], state=state))
            if state == "baseline":
                with pytest.raises(ValidationError):
                    future.result(5)
            else:
                assert future.result(5)["state"] == "cleared"
