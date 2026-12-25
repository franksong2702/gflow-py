"""Extension activity in local stats. Real host and pipe, no Chrome page and no account."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time

import pytest

from gflow import _extension_host as bridge, _extension_stats, _stats
from gflow.exceptions import GFlowError
from _stats_support import settled_report
from test_extension_bridge import PROJECT, SHOT, _start, call, connected, home, issue_quote, pytestmark, read, send  # noqa: F401
from test_extension_upload import MEDIA, answer, frame  # noqa: F401


@pytest.fixture(autouse=True)
def collecting(monkeypatch):
    monkeypatch.setenv("GFLOW_STATS", "1")


def kinds(expected):
    """The host writes from its own process, so allow it a moment."""
    deadline = time.monotonic() + 5
    while True:
        found = [e["event"] for e in _stats.report("demo").get("extension_events", [])][::-1]
        if found == expected or time.monotonic() > deadline:
            return found
        time.sleep(0.05)


@pytest.mark.parametrize("final,ending", [
    (dict(clicked=True), ["extension_click_reported"]),
    (dict(error="unverified", stopped_before_click=True), ["extension_stopped_before_click"]),
    (dict(error="unverified"), ["extension_click_uncertain"]),
    (dict(error="risk", clicked=True, stage="watch"), ["extension_click_reported", "extension_risk_page_watch"]),
    (dict(error="risk", stage="private page text"), ["extension_risk_page_unknown", "extension_click_uncertain"]),
])
@pytest.mark.parametrize("duration", [10, None])
def test_each_paid_click_is_recorded_once(home, final, ending, duration):  # noqa: F811
    with connected(render=True) as proc, ThreadPoolExecutor(1) as pool:
        quote = issue_quote(proc, duration=duration)
        future = pool.submit(bridge.generate, "demo", PROJECT, quote_id=quote, **{**SHOT, "duration": duration})
        token = read(proc)["id"]
        send(proc, dict(op="commit", id=token, credits=30))
        assert read(proc)["op"] == "commit_permit"
        if final.get("clicked"):
            send(proc, dict(op="dispatched", id=token, clicked=True))
        send(proc, dict(id=token, **final))
        if final.get("error") == "risk":
            with pytest.raises(GFlowError):
                future.result(5)
        else:
            future.result(5)
        permit = "extension_click_permitted_" + ("video" if duration else "image")
        assert kinds(["extension_quote_requested", permit, *ending]) == ["extension_quote_requested", permit, *ending]
        report = _stats.report("demo")
        write, = report["guarded_writes"]
        assert write["transport"] == "extension" and write["operation"].startswith("generate_")
        assert report["attempts"] == 0, "SDK generation totals must not change"
        text = json.dumps([report, _stats.report("demo", diagnostic=True)])
        assert all(s not in text for s in ("private", SHOT["prompt"], "a.png", PROJECT))


def test_refusal_before_the_permit_is_not_a_click(home):  # noqa: F811
    with connected(render=True) as proc, ThreadPoolExecutor(1) as pool:
        future = _start(pool, proc)
        token = read(proc)["id"]
        send(proc, dict(op="commit", id=token, credits=31))
        with pytest.raises(GFlowError):
            future.result(5)
    assert kinds(["extension_quote_requested"]) == ["extension_quote_requested"]


def test_upload_and_original_are_recorded(frame):  # noqa: F811
    with connected(render=True) as proc, ThreadPoolExecutor(1) as pool:
        future = pool.submit(call, "web", "upload", frame)
        answer(proc, state="found", media=MEDIA)
        future.result(6)
        future = pool.submit(bridge.control, "demo", PROJECT, "original", media=MEDIA)
        send(proc, dict(id=read(proc)["id"], state="requested", media=MEDIA))
        future.result(6)
        expected = ["extension_upload_sent", "extension_original_requested"]
        assert kinds(expected) == expected
    report = _stats.report("demo", diagnostic=True)
    assert report["upload_attempts"]["upload_image"] == 1
    assert report["guarded_writes"][0]["operation"] == "upload_image"


def test_callers_opt_out_reaches_a_host_started_by_chrome(home, monkeypatch):  # noqa: F811
    with connected(render=True) as proc:
        monkeypatch.setenv("GFLOW_STATS", "0")  # the running host still has 1
        issue_quote(proc)
        monkeypatch.setenv("GFLOW_STATS", "1")
        issue_quote(proc)
        assert kinds(["extension_quote_requested"]) == ["extension_quote_requested"]


def test_broken_stats_never_change_a_result(home):  # noqa: F811
    path = _stats._path("demo")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"not a database" * 100)
    with connected(render=True) as proc, ThreadPoolExecutor(1) as pool:
        future = _start(pool, proc)
        token = read(proc)["id"]
        send(proc, dict(op="commit", id=token, credits=30))
        assert read(proc)["op"] == "commit_permit"
        send(proc, dict(id=token, clicked=True))
        assert future.result(5)["click_reported"]


def test_late_risk_reports_name_who_saw_them(home):  # noqa: F811
    with connected(render=True) as proc:
        send(proc, dict(id="0" * 32, error="risk"))
        assert read(proc)["paused_reason"]
    assert kinds(["extension_risk_host"]) == ["extension_risk_host"]
    host = Path(os.environ["GFLOW_HOME"], "chrome-quote", "host")
    with subprocess.Popen([host, bridge.ORIGIN], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        send(proc, dict(project=PROJECT, version=bridge.VERSION, risk=True))
        assert proc.wait(timeout=6) == 0
    assert kinds(["extension_risk_host", "extension_risk_worker"])[-1] == "extension_risk_worker"


def test_spacing_spans_both_paths_and_day_boundaries(home):  # noqa: F811
    _stats.event("demo", "session_login")
    settled_report("demo")
    now = time.time()
    db = sqlite3.connect(_stats._path("demo"))
    with db:
        db.executemany("INSERT INTO events VALUES(?,?,NULL)", [
            (now - 2 * 86400, "request_browser_guarded"),
            (now - 40, "extension_quote_requested"),
            (now - 30, "extension_click_permitted_video"),
            (now - 10, "request_browser_guarded"),
            (now - 5, "extension_risk_page_watch"),
            (now - 4, "extension_private_text"),
        ])
    db.close()
    report = _stats.report("demo", diagnostic=True)
    assert [(e["event"], round(e["previous_write_age_seconds"])) for e in report["extension_events"]] == [
        ("extension_risk_page_watch", 5), ("extension_click_permitted_video", 172770),
        ("extension_quote_requested", 172760)]
    assert [(w["transport"], round(w["previous_write_age_seconds"])) for w in report["guarded_writes"]] == [
        ("browser", 20), ("extension", 172770)]
    assert "private" not in json.dumps(report) and '"at"' not in json.dumps(report)


def test_every_page_stage_has_a_fixed_event():
    assert all("extension_risk_page_" + s in _extension_stats.KINDS for s in bridge.STAGES)


def test_host_exit_keeps_a_write_that_was_still_queued(home, monkeypatch):  # noqa: F811
    """The host leaves as soon as Chrome disconnects, often before a slow first commit."""
    real = _stats._Writer._commit

    def slow(self, write):
        time.sleep(0.3)
        real(self, write)
    monkeypatch.setattr(_stats._Writer, "_commit", slow)
    _stats.event("demo", _extension_stats.QUOTE)
    writer = _stats._writer(_stats._path("demo"))
    assert writer.queue, "the 5 ms wait must not cover a slow commit"
    _stats.flush()
    assert not writer.queue
    monkeypatch.setattr(_stats._Writer, "_commit", real)
    assert kinds(["extension_quote_requested"]) == ["extension_quote_requested"]


def test_flush_is_bounded_and_never_raises(home, monkeypatch):  # noqa: F811
    monkeypatch.setattr(_stats._Writer, "_commit", lambda self, write: time.sleep(1))
    _stats.event("demo", _extension_stats.QUOTE)
    started = time.monotonic()
    _stats.flush(0.1)
    assert time.monotonic() - started < 0.6
    monkeypatch.setattr(_stats, "_writers", None)
    _stats.flush()
