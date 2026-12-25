"""No account. Only the browser is stubbed. Use real shot locks, originals and export."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

from click.testing import CliRunner
import pytest

from gflow import _daily_budget
from gflow import _production_io as io
from gflow._extension_generation import Shot
from gflow._mcp_pause import PauseStore
from gflow._production import execute, SCHEMA
from gflow.cli.main import cli
from gflow.exceptions import GFlowError, RiskChallengedError, ValidationError

PROJECT = str(UUID(int=123))


def media(n):
    return str(UUID(int=n + 1000))


def make_file(path, n, video=False):
    opts = ["-c:v", "mpeg4"] if video else ["-frames:v", "1"]
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=0x{n * 20:02x}aa55:s=720x1280:r=24:d=3",
            *opts,
            str(path),
        ],
        check=True,
    )
    return path


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "home"))
    _daily_budget.update(10_000)
    monkeypatch.delenv("GFLOW_MAX_CREDITS", raising=False)
    monkeypatch.delenv("GFLOW_CHROME_DOWNLOADS", raising=False)
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    plan = tmp_path / "film.json"
    plan.write_text(
        json.dumps(
            dict(
                schema=SCHEMA,
                project_id=PROJECT,
                frames=[dict(id="pose", references=["puppy.png"], prompt="pose", review="producer")],
                shots=[
                    dict(id="reach", frames=["pose"], prompt="reach", seconds=3, review="producer"),
                    dict(id="smile", frames=["pose"], prompt="smile", seconds=3, review="agent"),
                ],
            )
        )
    )
    env = SimpleNamespace(plan=plan, clicks=[], actions=[], price=5, image=2, fault="", clock=1700000000000)
    monkeypatch.setattr(io, "time", SimpleNamespace(time_ns=lambda: env.clock * 1000000))
    monkeypatch.setattr(io.bridge, "_request", lambda *a, **k: pytest.fail("unexpected browser connection"))

    def control(profile, project, action, **kw):
        assert project == PROJECT
        env.actions.append(action)
        if action == "references":
            return dict(ids=[media(100)])
        if action == "upload":
            return dict(media=media(200 + len(env.actions)))
        if action == "billing-start":
            env.nonce = kw["nonce"]
            return dict(state="baseline")
        if action == "billing-cancel":
            assert kw["nonce"] == env.nonce
            if env.fault == "offline":
                raise OSError
            return dict(state="cleared")
        if action == "billing-end":
            if env.fault == "billing":
                raise ValidationError("ledger not readable")
            return dict(state="matched", second=env.clock, debit=env.clicks[-1]["credits"])
        if action == "find":
            return dict(state="found", editor=media(300 + len(env.clicks)), title="clip", media=kw["media"])
        assert action == "editor-download"
        make_file(downloads / (media(len(env.clicks)) + ".mp4"), len(env.clicks), True)
        return dict(state="requested")

    def quote(profile, project, assets, duration, *, story_ids):
        assert project == PROJECT and len(assets) == len(story_ids)
        return dict(
            estimated_credits=env.price if duration else env.image, submitted=False, quote_id="fixture"
        )

    def generate(profile, **task):
        s = Shot(profile, task)

        def send():
            s.reserve(task["credits"])
            s.granted = True
            env.clicks.append(task)
            if env.fault == "disconnect":
                raise OSError
            s.note_click()
            if env.fault == "challenge":
                raise RiskChallengedError("Simulated challenge")
            return dict(clicked=True, media=media(len(env.clicks)))

        return s.run(send)

    monkeypatch.setattr(io.bridge, "request", quote)
    monkeypatch.setattr(io.bridge, "control", control)
    monkeypatch.setattr(io.bridge, "generate", generate)

    def call(action="status", **kw):
        if action == "run":
            env.clock += 10000
        rev = kw.pop("revision", None)
        if rev is None and action != "status":
            rev = call()["revision"]
        return execute("demo", PROJECT, plan, "film", action, rev, **kw)

    env.call = call
    return env


def offer(j, upload=False):
    o = j.call("quote", tag_prompts=True, allow_upload=upload)["offer"]
    return j.call(
        "authorize", reviewer="producer", note="signed off", approval=o["approval"], cap=o["total"]
    )["offer"]


def run(j, o, step):
    return j.call("run", step=step, approval=o["approval"], cap=o["total"])


def decide(j, k, action="approve", **args):
    return j.call(action, step=k, reviewer="producer", note="visual review", **args)


def image(j):
    result = run(j, offer(j), "pose")
    assert result["state"] == "archive"
    take = result["attempts"][-1]
    path = make_file(j.plan.parent / f"still{len(j.clicks)}.png", len(j.clicks))
    args = dict(step="pose", click_id=take["click_id"], confirm_original=True, original=path)
    with pytest.raises(GFlowError):
        j.call("archive", media=media(99), **args)
    done = j.call("archive", media=media(len(j.clicks)), **args)
    assert done["state"] == "review"
    assert Path(done["attempts"][-1]["path"]).read_bytes() == path.read_bytes()
    return done


def test_two_shot_retake(job):
    j = job
    frame = image(j)
    with pytest.raises(GFlowError):
        offer(j, True)
    decide(j, "pose")
    with pytest.raises(GFlowError):
        offer(j)
    first = offer(j, True)
    assert first["total"] == 12 and j.call()["initial_total"] == 12
    assert first["items"][0]["frame_versions"] == {"pose": 1}
    held = run(j, first, "reach")
    assert held["state"] == "review"
    with pytest.raises(GFlowError):
        run(j, first, "smile")
    with pytest.raises(GFlowError):
        j.call("approve", step="reach", reviewer="agent", note="skip")
    assert len(j.clicks) == 2
    old = Path(held["attempts"][-1]["path"])
    decide(j, "reach", "retake", prompt="show continuous contact")
    with pytest.raises(GFlowError):
        run(j, first, "reach")
    new = offer(j, True)
    assert new["items"][0]["prompt_sha256"] != first["items"][0]["prompt_sha256"]
    assert new["total"] == 17 and new["remaining"] == 10
    with pytest.raises(GFlowError):
        j.call("run", step="reach", approval=new["approval"], cap=12)
    second = run(j, new, "reach")
    assert old.exists() and Path(second["attempts"][-1]["path"]) != old
    assert j.clicks[-1]["prompt"].startswith("show continuous contact")
    decide(j, "reach")
    run(j, new, "smile")
    result = decide(j, "smile")
    assert result["matched"] == result["committed"] == 17 and result["retake_committed"] == 5
    assert result["selected"] == {"pose": 1, "reach": 2, "smile": 1}
    assert len(set(t["key"] for t in j.clicks)) == len(j.clicks) == 4
    assert j.actions.count("upload") == 1
    assert result["attempts"][0]["sha256"] == frame["attempts"][0]["sha256"]
    movie = j.call("export", output=j.plan.parent / "final.mp4")
    assert movie["seconds"] == 6 and movie["originals"] == [a["sha256"] for a in result["attempts"][2:]]
    with pytest.raises(GFlowError):
        j.call("export", output=j.plan.parent / "final.mp4")


def test_select_and_invalidate(job):
    j = job
    j.image = 0
    image(j)
    decide(j, "pose", "retake")
    image(j)
    decide(j, "pose")
    run(j, offer(j, True), "reach")
    decide(j, "reach")
    snap = decide(j, "pose", "select", take=1)
    assert snap["selected"] == {"pose": 1} and snap["next_step"] == "reach"
    assert snap["attempts"][-1]["state"] == "superseded"
    assert snap["committed"] == 5 and snap["offer"] is None


def test_lost_click_no_replay(job):
    j = job
    o = offer(j)
    j.fault = "disconnect"
    for _ in range(2):
        with pytest.raises(GFlowError):
            run(j, o, "pose")
    snap = j.call()
    assert snap["state"] == "stop" and snap["committed"] == 2 and not snap["matched"]
    assert len(j.clicks) == 1


def test_stale_price_pause_and_revision(job):
    j = job
    o = offer(j)
    j.image = 8
    with pytest.raises(GFlowError):
        run(j, o, "pose")
    with pytest.raises(GFlowError):
        j.call("quote", revision=0, tag_prompts=True)
    PauseStore("demo").record("risk")
    with pytest.raises(GFlowError):
        offer(j)
    assert not j.clicks


def test_cli_offline_status(job):
    runner = CliRunner()
    assert runner.invoke(cli, ["-p", "demo", "web", "bind", PROJECT]).exit_code == 0
    result = runner.invoke(cli, ["web", "production", "status", str(job.plan), "--key", "film"])
    assert result.exit_code == 0 and json.loads(result.output)["next_step"] == "pose"
    assert not job.actions


def test_manual_debit_after_interruption(job):
    j = job
    j.fault = "billing"
    with pytest.raises(GFlowError):
        image(j)
    state = j.call()
    assert state["state"] == "reconcile"
    assert state["committed"] == 2 and state["matched"] == 0
    with pytest.raises(GFlowError):
        decide(j, "pose")
    a = state["attempts"][0]
    observation = {
        "before": 100,
        "after": 98,
        "from": j.clock - 1000,
        "until": j.clock + 1000,
        "entries": [dict(category="Google Flow", amount=-2, time=j.clock)],
    }
    activity = j.plan.parent / "activity.json"
    activity.write_text(
        json.dumps(
            dict(schema="gflow.activity-recovery/1", shot=1, sha256=a["sha256"], observation=observation)
        )
    )
    fixed = j.call("reconcile", step="pose", activity=activity)
    assert fixed["attempts"][0]["manual_debit"] and fixed["matched"] == 2
    with pytest.raises(GFlowError):
        j.call("reconcile", step="pose", activity=activity)
    assert len(j.clicks) == 1


def test_tampered_archive_blocks_next_quote(job):
    result = image(job)
    decide(job, "pose")
    Path(result["attempts"][0]["path"]).write_bytes(b"unrelated file")
    with pytest.raises(GFlowError):
        offer(job, True)
    assert "upload" not in job.actions


def test_independent_shot_survives_frame_replacement(job):
    j = job
    plan = json.loads(j.plan.read_text())
    plan["frames"].append(dict(id="other", references=["puppy.png"], prompt="second pose", review="agent"))
    plan["shots"][1]["frames"] = ["other"]
    j.plan.write_text(json.dumps(plan))
    frame = image(j)
    decide(j, "pose")
    result = run(j, j.call()["offer"], "other")
    take = result["attempts"][-1]
    j.call(
        "archive",
        step="other",
        click_id=take["click_id"],
        media=media(2),
        original=make_file(j.plan.parent / "other.png", 2),
        confirm_original=True,
    )
    decide(j, "other")
    videos = offer(j, True)
    for k in ("reach", "smile"):
        run(j, videos, k)
        decide(j, k)
    retake = decide(j, "pose", "retake")
    assert retake["selected"] == {"other": 1, "smile": 1}
    assert retake["committed"] == 14
    assert Path(frame["attempts"][0]["path"]).exists()
    image(j)
    decide(j, "pose")
    changed = offer(j, True)
    assert [i["id"] for i in changed["items"]] == ["reach"]
    run(j, changed, "reach")
    done = decide(j, "reach")
    assert done["selected"] == dict(pose=2, other=1, reach=2, smile=1)
    assert len(j.clicks) == 6


def test_producer_budget_required_even_for_agent_retake(job):
    j = job
    image(j)
    decide(j, "pose")
    o = offer(j, True)
    run(j, o, "reach")
    decide(j, "reach")
    run(j, o, "smile")
    j.call("retake", step="smile", reviewer="agent", note="continuity")
    snap = j.call("quote", tag_prompts=True, allow_upload=True)
    new = snap["offer"]
    assert snap["ceiling"] == 12 and new["total"] == 17
    with pytest.raises(GFlowError):
        run(j, new, "smile")
    with pytest.raises(GFlowError):
        j.call("authorize", reviewer="agent", note="self", approval=new["approval"], cap=17)
    with pytest.raises(GFlowError):
        j.call("authorize", reviewer="producer", note="old", approval=o["approval"], cap=17)
    assert len(j.clicks) == 3
    j.call("authorize", reviewer="producer", note="one new take", approval=new["approval"], cap=17)
    run(j, new, "smile")
    assert len(j.clicks) == 4 and j.call()["approvals"][-1]["previous"] == 12


@pytest.mark.parametrize("video", [False, True])
def test_interrupted_take_adopt_and_resume(job, video, monkeypatch):
    j = job
    if video:
        image(j)
        decide(j, "pose")
    k = "reach" if video else "pose"
    o = offer(j, video)
    j.fault = "disconnect"
    with pytest.raises(GFlowError):
        run(j, o, k)
    n = len(j.clicks)
    state = j.call()
    assert state["state"] == "stop" and not state["recovery"]["reported"]
    path = make_file(j.plan.parent / ("manual.mp4" if video else "manual.jpg"), n, video)
    kw = dict(
        step=k,
        media=media(n),
        original=path,
        confirm_original=True,
        reviewer="producer",
        note="verified original",
    )
    with pytest.raises(GFlowError):
        j.call("archive", click_id=media(77), **kw)
    tag = state["attempts"][-1]["tracking_tag"]
    assert j.clicks[-1]["prompt"].endswith(f"[Shot ID: {tag}]")
    if video:
        publish = io.publish

        def interrupted_publish(*args):
            publish(*args)
            raise OSError("interrupted after original was copied")

        with monkeypatch.context() as m:
            m.setattr(io, "publish", interrupted_publish)
            with pytest.raises(OSError):
                j.call("archive", click_id=state["recovery"]["click_id"], **kw)
    snap = j.call("archive", click_id=state["recovery"]["click_id"], **kw)
    assert snap["state"] == "reconcile" and snap["attempts"][-1]["manual_media"]
    a = snap["attempts"][-1]
    observation = {
        "before": 100,
        "after": 100 - a["price"],
        "from": j.clock - 1000,
        "until": j.clock + 1000,
        "entries": [dict(category="Google Flow", amount=-a["price"], time=j.clock)],
    }
    activity = j.plan.parent / "recovery.json"
    activity.write_text(
        json.dumps(
            dict(schema="gflow.activity-recovery/1", shot=1, sha256=a["sha256"], observation=observation)
        )
    )
    j.call("reconcile", step=k, activity=activity)
    decide(j, k)
    j.fault = ""
    assert len(j.clicks) == n
    run(j, o if video else offer(j, True), "smile" if video else "reach")
    assert len(j.clicks) == n + 1 and len(set(t["key"] for t in j.clicks)) == n + 1


def test_proven_preclick_refusal_releases_only_unspent_reservation(job, monkeypatch):
    j = job

    def refused(*a, **kw):
        raise ValidationError("No permit", charged="no")

    o = offer(j)
    with monkeypatch.context() as m:
        m.setattr(io.bridge, "generate", refused)
        with pytest.raises(GFlowError):
            run(j, o, "pose")
    snap = j.call()
    assert j.actions[-1] == "billing-cancel" and not snap["attempts"][-1]["billing_reset_required"]
    assert snap["committed"] == 0 and not snap["offer"] and not j.clicks
    with pytest.raises(GFlowError):
        run(j, o, "pose")
    run(j, offer(j), "pose")
    assert len(j.clicks) == 1


def test_frame_prompt_retake_uses_new_text(job):
    j = job
    image(j)
    decide(j, "pose", "retake", prompt="new view")
    run(j, offer(j), "pose")
    assert j.clicks[-1]["prompt"].startswith("new view\n[Shot ID:")


@pytest.mark.parametrize("phase", ["missing", "before_permit", "stopped", "unknown", "clicked"])
def test_void_only_before_submission(job, monkeypatch, phase):
    j = job
    o = offer(j)
    shots = []

    def interrupt(profile, **task):
        shot = Shot(profile, task)
        shots.append(shot)
        if phase == "before_permit":
            shot.store.save(shot.initial_record(), start=True)
        elif phase != "missing":
            shot.reserve(task["credits"])
            shot.granted = True
            if phase != "unknown":
                shot.note_click(stopped=phase == "stopped")
        raise OSError

    with monkeypatch.context() as m:
        m.setattr(io.bridge, "generate", interrupt)
        with pytest.raises(GFlowError):
            run(j, o, "pose")
    assert j.call()["state"] == "stop"
    args = dict(step="pose", reviewer="producer", note="checked original and billing")
    with pytest.raises(GFlowError):
        j.call("void", **args)
    if phase in ("unknown", "clicked"):
        with pytest.raises(GFlowError):
            j.call("void", confirm_no_charge=True, **args)
        assert "billing-cancel" not in j.actions
        assert j.call()["committed"] == 2 and j.call()["project_pending"]
        return
    if phase == "missing":
        j.fault = "offline"
    snap = j.call("void", confirm_no_charge=True, **args)
    assert j.actions[-1] == "billing-cancel"
    assert snap["attempts"][-1]["billing_reset_required"] == (phase == "missing")
    j.fault = ""
    assert snap["state"] == "quote" and not snap["committed"] and not snap["project_pending"]
    assert shots[0].run(lambda: pytest.fail("late request executed"))["phase"] == "closed_by_operator"
    run(j, offer(j), "pose")
    assert len(j.clicks) == 1


def test_challenge_preserves_signal_pause_and_commitment(job):
    approved = offer(job)
    job.fault = "challenge"
    with pytest.raises(RiskChallengedError) as caught:
        run(job, approved, "pose")
    assert caught.value.charged == "maybe" and not caught.value.retriable
    snap = job.call()
    assert snap["state"] == "stop" and snap["paused"] == caught.value.error_code
    assert snap["committed"] == 2 and snap["matched"] == 0
    with pytest.raises(RiskChallengedError):
        run(job, approved, "pose")
    assert len(job.clicks) == 1


def test_pause_during_cleanup_reports_durable_void(job, monkeypatch):
    approved = offer(job)
    with monkeypatch.context() as m:

        def disconnect(*args, **kwargs):
            raise OSError

        m.setattr(io.bridge, "generate", disconnect)
        with pytest.raises(GFlowError):
            run(job, approved, "pose")

    def paused(profile, project, action, **kwargs):
        assert action == "billing-cancel"
        PauseStore(profile).record("risk")
        raise RiskChallengedError("Paused")

    monkeypatch.setattr(io.bridge, "control", paused)
    with pytest.raises(RiskChallengedError, match="already recorded as not_submitted"):
        job.call("void", step="pose", reviewer="producer", note="verified", confirm_no_charge=True)
    snap = job.call()
    assert snap["state"] == "stop" and snap["paused"]
    assert snap["attempts"][-1]["state"] == "not_submitted"
    assert snap["attempts"][-1]["billing_reset_required"] and not snap["committed"]
    assert not job.clicks


def test_pause_while_waiting_for_the_slot_opens_no_attempt(job, monkeypatch):
    o = offer(job)
    monkeypatch.setattr(io._pacing, "wait_for_slot", Mock(side_effect=RiskChallengedError("paused")))
    with pytest.raises(RiskChallengedError):
        run(job, o, "pose")
    assert not job.clicks and "billing-start" not in job.actions
    assert not job.call()["attempts"]
