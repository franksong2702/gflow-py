"""Two independent clients, synthetic PNGs, local video files, no live bridge."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from uuid import UUID

import pytest

from gflow import _daily_budget
from gflow import _storyboard as story
from gflow._extension_generation import Shot
from gflow._mcp_pause import PauseStore
from gflow._story_handoff import handoff
from gflow.exceptions import GFlowError, ValidationError

PROJECT = str(UUID(int=1))
KEY = "six"
PROFILE = "offline"
PRICES = [3, 4, 5, 6, 7, 8]


@pytest.fixture
def plan(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path / "home"))
    _daily_budget.update(10_000)
    monkeypatch.delenv("GFLOW_CHROME_DOWNLOADS", raising=False)
    (tmp_path / "Downloads").mkdir()
    monkeypatch.setattr(story.bridge, "_request", lambda *a, **kw: pytest.fail("live bridge"))
    steps = []
    for i in range(6):
        name = f"frame{i}.png"
        # A locally constructed 1x1 RGB PNG; no image service.
        import struct
        import zlib

        def chunk(kind, data):
            return struct.pack(">I", len(data))+kind+data+struct.pack(">I", zlib.crc32(kind+data))

        png = b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        (tmp_path/name).write_bytes(png+chunk(b"IDAT", zlib.compress(bytes([0,i,0,0])))+chunk(b"IEND", b""))
        steps.append(dict(step_id=f"f{i}", op="upload_image", path=name, gallery_id=str(UUID(int=10+i))))
    for i in range(6):
        v = dict(op="generate_video", model="omni", aspect="9:16", resolution="720p", count=1,
                 wait=True, download=True, start_frame=f"$f{i}", duration=3, prompt=f"synthetic clip {i}",
                 step_id=f"s{i}", output=f"clip{i}.mp4")
        if i % 2:
            v["end_frame"] = "$f0"
        steps.append(v)
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(dict(project_id=PROJECT, steps=steps)))
    return path


def load(plan):
    project, sources, videos = story.parse(plan)
    board = story.Board(PROFILE, project, KEY, sources, videos)
    board.load()
    return board


def reader(plan):
    proc = subprocess.run([str(Path(sys.executable).with_name("gflow")), "-p", PROFILE,
                           "extension", "story-status", str(plan), "--key", KEY],
                          capture_output=True, text=True, check=True, env=dict(os.environ))
    assert "synthetic clip" not in proc.stdout and PROJECT not in proc.stdout
    return json.loads(proc.stdout)


@pytest.fixture
def prepared(plan, monkeypatch):
    def quote(profile, project, assets, seconds, story_ids):
        assert story_ids[0] == str(UUID(int=10+int(assets[0][5])))
        return dict(quote_id="synthetic", estimated_credits=PRICES[int(assets[0][5])])
    monkeypatch.setattr(story.bridge, "request", quote)
    b = load(plan)
    monkeypatch.setattr(b, "control", lambda op, **kw: dict(ids=[str(UUID(int=10+i)) for i in range(6)]))
    return b.prepare()


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg required")
def test_two_clients_six_shots(plan, prepared, monkeypatch):
    approval, cap = prepared["approval"], sum(PRICES)
    calls = []

    def dispatch(profile, **task):
        shot = Shot(profile, task)
        calls.append(task["key"])

        def exchange():
            shot.reserve(task["credits"])
            shot.granted = True
            shot.note_click()
            return dict(clicked=True, media=str(UUID(int=100+len(calls))))

        return shot.run(exchange)

    monkeypatch.setattr(story.bridge, "generate", dispatch)
    assert reader(plan)["quoted_total"] == cap
    with pytest.raises(ValidationError):
        load(plan).run(approval, cap-1)
    assert not calls
    ledger = plan.parent/"observed.json"
    evidence = dict(schema="gflow.activity/1", observations=[])
    for i in range(6):
        if i:
            with pytest.raises(ValidationError, match="previous charges"):
                load(plan).run(approval, cap)
        with pytest.raises(GFlowError) as exc:
            load(plan).run(approval, cap, ledger if i else None)
        assert exc.value.charged == "maybe" and len(calls) == i+1
        snap = reader(plan)
        assert snap["state"] == "stop" and snap["project_pending"] and not snap["retry"]
        assert snap["reserved_total"] == sum(PRICES[:i+1])
        with pytest.raises(GFlowError):
            load(plan).run(approval, cap, ledger if i else None)
        assert len(calls) == i+1
        src = plan.parent / f"original{i}.mp4"
        subprocess.run(["ffmpeg","-loglevel","error","-f","lavfi","-i",
                        f"color=0x{i*40:02x}aa55:s=720x1280:r=2:d=3","-c:v","mpeg4",str(src)], check=True)
        info = exc.value.details
        story.adopt(load(plan), i+1, info["click_id"], info["candidate"], src)
        assert (plan.parent/f"clip{i}.mp4").read_bytes() == src.read_bytes()
        stamp = load(plan).data["shots"][i]["dispatch_ms"]
        evidence["observations"].append({"from":stamp, "until":time.time_ns()//1_000_000,
            "before":100-sum(PRICES[:i]),"after":100-sum(PRICES[:i+1]),
            "entries":[dict(time=stamp, category="Google Flow", amount=-PRICES[i])]})
        ledger.write_text(json.dumps(evidence))
        from gflow._story_handoff import check_activity
        matched = check_activity(PROFILE, plan, KEY, ledger)
        assert matched["matched"] == i+1 and not matched["submitted"]
    snap = reader(plan)
    assert snap["state"] == "files_verified" and snap["billing"] == "observations_matched"
    assert len({s["sha256"] for s in snap["shots"]}) == 6
    assert load(plan).run(approval, cap, ledger)["verified"] == 6
    assert len(set(calls)) == len(calls) == 6
    from gflow._story_export import export_story
    target = plan.parent/"movie.mp4"
    result = export_story(PROFILE, plan, KEY, target)
    assert result["seconds"] == 18 and result["originals"] == [s["sha256"] for s in snap["shots"]]
    with pytest.raises(ValidationError, match="overwritten"):
        export_story(PROFILE, plan, KEY, target)
    (plan.parent/"clip0.mp4").write_bytes(b"replaced")
    with pytest.raises(ValidationError):
        load(plan)


@pytest.mark.parametrize("reason", ["quota","risk"])
def test_stopped_even_before_preparation(plan, reason):
    PauseStore(PROFILE).record(reason)
    assert handoff(PROFILE, plan, KEY)["state"] == "stop"
    with pytest.raises(GFlowError):
        story.execute(PROFILE, plan, KEY, prepare=True, approval=None, cap=None)


def test_dispatch_loss_before_host_receipt(plan, prepared, monkeypatch):
    calls = []

    def lost(*a, **kw):
        calls.append(True)
        raise story.uncertain()

    monkeypatch.setattr(story.bridge, "generate", lost)
    for _ in range(2):
        with pytest.raises(GFlowError):
            load(plan).run(prepared["approval"], prepared["total"])
    assert calls == [True]
    with pytest.raises(ValidationError, match="Missing shot"):
        handoff(PROFILE, plan, KEY)


def test_different_ids_same_file(plan, monkeypatch):
    board = load(plan)
    file = plan.parent/"duplicate.mp4"
    file.write_bytes(b"same bytes")
    board.data["shots"][0]["hash"] = story.file_hash(file)
    board.data["shots"][1]["since"] = 1
    monkeypatch.setattr(story, "original", lambda *a: file)
    with pytest.raises(ValidationError, match="Duplicate original"):
        board.download(1, str(UUID(int=500)))
    assert not (plan.parent/"clip1.mp4").exists()


def test_tagged_no_receipt_no_gallery_search(plan, prepared):
    board = load(plan)
    board.data.update(tags=["a"*32]*6, cap=33)
    board.save()
    shot = Shot(PROFILE, board.task(0))

    def interrupted():
        shot.reserve(3)
        shot.granted = True
        shot.note_click()
        return dict(clicked=True, error="unverified")

    shot.run(interrupted)
    with pytest.raises(GFlowError) as exc:
        board.advance_checked(0)
    assert not exc.value.retriable and exc.value.charged == "maybe"
    assert handoff(PROFILE, plan, KEY)["state"] == "stop"
    with pytest.raises(GFlowError):
        board.prepare(tagged=True)


@pytest.mark.parametrize("bad", [None, True, -1, 1.2, 2**53])
def test_invalid_prices_not_approvable(plan, prepared, monkeypatch, bad):
    b = load(plan)
    del b.data["prices"]
    monkeypatch.setattr(story.bridge, "request", lambda *a, **kw: dict(quote_id="x", estimated_credits=bad))
    with pytest.raises(ValidationError, match="Invalid web price"):
        b.prepare()
    assert "prices" not in b.data


def test_recovery_cannot_start_unsubmitted_shot(plan, prepared):
    board = load(plan)
    board.retry_files = True
    with pytest.raises(ValidationError, match="File recovery"):
        board.run(prepared["approval"], prepared["total"])
    assert not any(load(plan).data["shots"])


@pytest.mark.parametrize("fault", ["refund","duplicate","wrong_time","different_product","balance","wrong_price","empty","edited"])
def test_unverifiable_activity_blocks(fault):
    from gflow._story_billing import reconcile

    data = dict(shots=[dict(dispatch_ms=500)], prices=[5])
    item = dict(time=520, category="Google Flow", amount=-5)
    row = {"from":490,"until":530,"before":100,"after":95,"entries":[item]}
    import tempfile
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory)/"observations.json"

        def observe():
            source.write_text(json.dumps(dict(schema="gflow.activity/1", observations=[row])))
            return reconcile(data, source, 1)

        if fault == "edited":
            assert observe() == (5,)
            row["until"] += 1
        elif fault == "refund":
            row["entries"].append(dict(time=525, category="Google Flow", amount=5))
        elif fault == "duplicate":
            row["entries"].append(item.copy())
        elif fault == "wrong_time":
            item["time"] = 489
        elif fault == "different_product":
            item["category"] = "Other"
        elif fault == "balance":
            row["after"] = 94
        elif fault == "empty":
            row["entries"].clear()
        else:
            item["amount"] = -6
        with pytest.raises(ValidationError, match="Stop"):
            observe()


@pytest.mark.parametrize("failure", ["none", "cost", "missing", "wrong-editor", "risk", "recover"])
def test_explicit_full_movie(plan, prepared, monkeypatch, failure):
    from gflow._story_produce import produce
    from gflow.exceptions import RiskChallengedError
    from gflow._story_bridge import envelope, receipt
    from types import SimpleNamespace
    b = load(plan)
    b.data["tags"] = [f"{n:032x}" for n in range(6)]
    b.save()
    approval = b.summary()["approval"]
    clicks, receipts, files = [], [], []
    target = plan.parent/"movie.mp4"
    clock = [1700000000000000000]
    import gflow._story_produce as production
    fake = SimpleNamespace(time_ns=lambda:clock[0], sleep=lambda n: pytest.fail("unexpected poll"))
    monkeypatch.setattr(production, "time", fake)
    monkeypatch.setattr(story, "time", fake)

    def dispatch(profile, **task):
        shot = Shot(profile, task)
        clicks.append(task["key"])

        def exchange():
            shot.reserve(task["credits"])
            shot.granted = True
            shot.note_click()
            if failure == "missing":
                return dict(clicked=True)
            return dict(clicked=True, media=str(UUID(int=100+len(clicks))))

        return shot.run(exchange)

    def control(profile, project, action, **kw):
        msg=envelope(dict(action=action,project=project,**kw),profile,project,"test")
        if action=="billing-start":
            clock[0]+=10_000_000_000
            if failure=="risk":
                raise RiskChallengedError("stop")
            return receipt(msg,dict(state="baseline"))
        if action=="billing-end":
            receipts.append(len(clicks))
            if failure == "recover" and len(clicks) == 3:
                raise ValidationError("Activity refresh interrupted")
            return receipt(msg,dict(state="matched",second=clock[0]//1_000_000,
                                    debit=99 if failure=="cost" else PRICES[len(clicks)-1]))
        editor=str(UUID(int=200+len(clicks)))
        if action=="find":
            assert kw["media"]==str(UUID(int=100+len(clicks)))
            return receipt(msg,dict(state="found", title="Verified clip",editor=editor,
                                    media=PROJECT if failure=="wrong-editor" else None))
        assert action=="editor-download" and kw["editor"]==editor
        src=plan.parent/"Downloads"/(str(UUID(int=100+len(clicks)))+".mp4")
        files.append(src)
        subprocess.run(["ffmpeg","-loglevel","error","-f","lavfi","-i",
                        f"color=0x{len(files)*32:02x}aa55:s=720x1280:r=24:d=3","-c:v","mpeg4",str(src)], check=True)
        return receipt(msg,dict(state="requested",title="Verified clip",editor=editor))

    monkeypatch.setenv("GFLOW_EXTENSION_GENERATE","1")
    monkeypatch.setattr(story.bridge,"control",control)
    monkeypatch.setattr(story.bridge,"generate",dispatch)

    def run():
        return produce(PROFILE,plan,KEY,approval,sum(PRICES),target)

    if failure == "recover":
        from gflow._story_handoff import check_activity
        with pytest.raises(GFlowError):
            run()
        with pytest.raises(GFlowError):
            run()
        snap = handoff(PROFILE, plan, KEY)
        assert snap["state"] == "stop" and snap["recovery_shot"] == len(clicks) == 3
        previous = load(plan).data["activity_hashes"]
        stamp = clock[0] // 1_000_000
        entry = dict(time=stamp, category="Google Flow", amount=-PRICES[2])
        observation = {"from": stamp-1000, "until": stamp+1000, "before": 50, "after": 45, "entries": [entry]}
        evidence = dict(schema="gflow.activity-recovery/1", shot=3, sha256=snap["shots"][2]["sha256"],
                        observation=observation)
        path = plan.parent / "recovery.json"
        for bad in (dict(shot=2), dict(sha256="wrong"), dict(observation=dict(observation, after=42))):
            path.write_text(json.dumps(dict(evidence, **bad)))
            with pytest.raises(GFlowError):
                check_activity(PROFILE, plan, KEY, path)
        path.write_text(json.dumps(evidence))
        PauseStore(PROFILE).record("risk")
        with pytest.raises(GFlowError):
            check_activity(PROFILE, plan, KEY, path)
        PauseStore(PROFILE).clear("risk")
        result = check_activity(PROFILE, plan, KEY, path)
        assert result["recovered_shot"] == 3 and not result["submitted"]
        assert handoff(PROFILE, plan, KEY)["shots"][2]["manual_debit"] is True
        assert len(clicks) == 3 and load(plan).data["activity_hashes"][:2] == previous
        with pytest.raises(GFlowError):
            check_activity(PROFILE, plan, KEY, path)
    elif failure!="none":
        with pytest.raises(GFlowError):
            run()
        if failure!="risk":
            with pytest.raises(GFlowError):
                run()
        assert len(clicks)==(0 if failure=="risk" else 1) and not target.exists()
        return
    result=run()
    assert len(files)==len(clicks)==len(set(clicks))==6 and receipts==list(range(1,7))
    assert result["submitted"] and result["submitted_count"] == (3 if failure == "recover" else 6)
    assert result["matched_credits"]==33 and result["seconds"]==18
    assert result["sha256"]==story.file_hash(target)
    with pytest.raises(GFlowError):
        run()
    assert len(clicks)==6


def test_a_card_id_is_checked_and_passed_to_the_page(monkeypatch, tmp_path):
    from gflow._story_bridge import envelope

    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.setenv("GFLOW_EXTENSION_GENERATE", "1")
    media, editor = str(UUID(int=41)), str(UUID(int=42))
    find = dict(project=PROJECT, action="find", title="Clip", prompt="A puppy waits")
    save = dict(project=PROJECT, action="editor-download", title="Clip", editor=editor)
    for task in (find, save):
        assert "card" not in envelope(task, "demo", PROJECT, "t")
        assert envelope(dict(task, card=media), "demo", PROJECT, "t")["card"] == media
        with pytest.raises(ValidationError, match="card ID"):
            envelope(dict(task, card="x"), "demo", PROJECT, "t")
