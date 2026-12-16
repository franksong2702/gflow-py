"""Synthetic web adapter: real named batch lock, checkpoints, CLI and MCP tools."""

import asyncio
import json
import os
import hashlib
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from click.testing import CliRunner

from gflow._batch import BatchStore, digest, plan_steps
from gflow._batch_engine import Driver, run
from gflow._batch_lock import exclusive
from gflow._batch_resolve import resolve
from gflow._mcp_pause import PauseStore
from gflow._web_batch import Artifact, Intent, Receipt, WebDriver
from gflow.exceptions import GFlowError, RiskChallengedError, ValidationError

START = "10000000-0000-4000-8000-000000000001"
END = "10000000-0000-4000-8000-000000000002"
MID = "10000000-0000-4000-8000-000000000003"
OTHER = "10000000-0000-4000-8000-000000000004"
STEP = dict(
    step_id="shot",
    op="generate_video",
    model="omni",
    prompt="private example",
    aspect_ratio="9:16",
    duration=10,
    resolution="720p",
    start_frame=START,
    end_frame=END,
)


class Fake:
    def __init__(self, case="normal"):
        self.case = case
        self.calls = []

    async def prepare(self, project, step):
        self.calls.append("prepare")
        if self.case == "pause":
            PauseStore("test").record("risk")
        return Intent(
            "",
            project,
            digest([dict(step, count=1), []]),
            31 if self.case == "price" else 30,
        )

    async def click(self, expected):
        if self.case == "exit-before-click":
            os._exit(70)
        self.calls.append("click")
        if self.case.startswith("exit"):
            with (Path(os.environ["GFLOW_HOME"]) / "clicks").open("a") as f:
                f.write("click\n")
            if self.case == "exit-before-receipt":
                os._exit(71)
        if self.case == "risk":
            raise RiskChallengedError("private example")
        if self.case == "lost":
            return None
        if self.case == "error":
            raise RuntimeError("private example")
        if self.case == "duplicate":
            return Receipt(expected, START)
        if self.case == "stale":
            return Receipt(replace(expected, attempt="other"), OTHER)
        if self.case == "different":
            return Receipt(replace(expected, project="elsewhere"), OTHER)
        return Receipt(expected, MID)

    async def ready(self, receipt):
        self.calls.append("ready")
        if self.case == "waiting":
            return "pending"
        bound = Receipt(receipt.intent, OTHER) if self.case == "wrong" else receipt
        return Artifact(bound, hashlib.sha256(b"broken").hexdigest())

    async def download(self, receipt, destination):
        self.calls.append("download")
        destination.write_bytes(b"broken")
        if self.case == "interrupted":
            raise TimeoutError
        return Receipt(receipt.intent, OTHER) if self.case == "wrong" else receipt


def tick(page, resume=False, step=STEP, cap=30, key="episode"):
    store = BatchStore("test", "project", key)
    with exclusive(store.path):
        return asyncio.run(
            run(WebDriver(page, 30), store, "project", [step], resume, None, cap)
        )


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.delenv("GFLOW_MAX_CREDITS", raising=False)


@pytest.mark.parametrize("case", ["lost", "duplicate", "stale", "different", "error"])
def test_no_inference_or_replay(case):
    fake = Fake(case)
    if case == "error":
        with pytest.raises(GFlowError) as err:
            tick(fake)
        assert "private example" not in str(err.value)
    else:
        tick(fake)
    for resume in (True, False):
        status = tick(fake, resume)
        assert status["status"] == "uncertain"
        assert status["steps"][0]["media_ids"] == []
        assert status["budget"]["estimated_committed"] == 30
    assert fake.calls == ["prepare", "click"]


@pytest.mark.parametrize("stage", ["ready", "download"])
def test_foreign_result_never_published(stage, tmp_path):
    tick(Fake())
    if stage == "download":
        tick(Fake(), True)
    fake = Fake("wrong")
    assert tick(fake, True)["status"] == "uncertain"
    assert tick(fake, True)["status"] == "uncertain"
    assert fake.calls == [stage] and not list(tmp_path.rglob("*.mp4"))


def test_pause_before_and_after_click():
    fake = Fake("risk")
    with pytest.raises(RiskChallengedError) as err:
        tick(fake)
    assert err.value.charged == "maybe" and "private" not in str(err.value)
    assert PauseStore("test").active() == "risk"
    assert tick(fake, True)["status"] == "uncertain"
    with pytest.raises(RiskChallengedError):
        tick(fake, key="other")
    assert fake.calls == ["prepare", "click"]


def test_budget_and_preclick_stop(monkeypatch):
    fake = Fake()
    for cap in (None, 29, True):
        with pytest.raises(GFlowError):
            tick(fake, cap=cap)
    monkeypatch.setenv("GFLOW_MAX_CREDITS", "29")
    with pytest.raises(GFlowError):
        tick(fake)
    monkeypatch.delenv("GFLOW_MAX_CREDITS")
    for case in ("price", "pause"):
        fake.case = case
        with pytest.raises(GFlowError):
            tick(fake)
    assert "click" not in fake.calls


def test_download_only_after_failure(tmp_path):
    tick(Fake())
    assert tick(Fake("waiting"), True)["steps"][0]["phase"] == "awaiting_result"
    tick(Fake(), True)
    for case in ("interrupted", "broken"):
        fake = Fake(case)
        with pytest.raises(GFlowError):
            tick(fake, True)
        assert fake.calls == ["download"]
        assert len(list(tmp_path.rglob("*.partial.mp4"))) == int(case == "broken")
    assert tick(fake)["steps"][0]["phase"] == "inspect_pending"


def test_saved_execution_path_is_immutable():
    page = Fake()
    tick(page)
    store = BatchStore("test", "project", "episode")
    with pytest.raises(ValidationError):
        tick(page, True, dict(STEP, prompt="changed"))
    with pytest.raises(ValidationError):
        asyncio.run(run(Driver(), store, "project", [STEP], True, None, None))
    with pytest.raises(ValidationError):
        asyncio.run(
            resolve(Driver(), store, "project", "shot", 1, "retry", None, False)
        )
    assert STEP["prompt"] not in store.path.read_text()
    legacy = BatchStore("test", "project", "legacy")
    legacy.save(dict(revision=1, steps=plan_steps([STEP])))
    with pytest.raises(ValidationError):
        tick(page, True, key="legacy")
    assert page.calls == ["prepare", "click"]


@pytest.mark.parametrize(
    "case,status",
    [("exit-before-receipt", "uncertain"), ("exit-after-receipt", "running")],
)
def test_process_death(case, status, tmp_path):
    result = subprocess.run([sys.executable, str(Path(__file__).resolve()), case])
    assert result.returncode == (71 if status == "uncertain" else 72)
    fake = Fake()
    result = tick(fake, True)
    assert result["status"] == status and result["budget"]["estimated_committed"] == 30
    assert fake.calls == ([] if status == "uncertain" else ["ready"])
    assert (tmp_path / "clicks").read_text() == "click\n"


def test_cli_to_mcp_without_sdk(monkeypatch, tmp_path):
    from gflow.cli.main import CliState, cli
    from gflow.mcp.server import create_server
    from gflow.cli import _batch_driver
    from gflow.mcp import tools_batch

    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected SDK/session access")

    page = Fake()
    monkeypatch.setattr(CliState, "make_client", forbidden)
    monkeypatch.setattr(_batch_driver, "session_driver", lambda *_: WebDriver(page, 30))
    monkeypatch.setattr(tools_batch, "MCPDriver", lambda *_: WebDriver(page, 30))
    manifest = dict(project_id="project", batch_key="episode", steps=[STEP])
    file = tmp_path / "plan.json"
    file.write_text(json.dumps(dict(manifest, max_credits=30)))
    cli_result = CliRunner().invoke(cli, ["--json", "-p", "test", "batch", str(file)])
    assert cli_result.exit_code == 0, cli_result.output
    assert json.loads(cli_result.output)["steps"][0]["phase"] == "awaiting_result"

    async def resume():
        server = create_server(profile="test", client_factory=forbidden)
        fn = (await server.get_tool("flow_batch_resume")).fn
        return await fn(**manifest)

    assert asyncio.run(resume())["steps"][0]["phase"] == "download_pending"
    assert page.calls == ["prepare", "click", "ready"]


def test_other_process_cannot_submit_while_plan_locked(tmp_path):
    store = BatchStore("test", "project", "episode")
    with exclusive(store.path):
        child = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "exit-before-receipt"],
            capture_output=True,
            text=True,
        )
        assert child.returncode == 1 and "checkpoint busy" in child.stderr
        assert not (tmp_path / "clicks").exists()
    assert not store.path.exists()


def test_second_web_plan_cannot_race_same_profile():
    store = BatchStore("test", "project", "episode")
    page = Fake()
    with exclusive(store.path.parent / "web-profile"):
        with pytest.raises(GFlowError, match="busy"):
            tick(page, key="second")
    assert page.calls == []


def test_file_published_before_checkpoint(monkeypatch):
    from gflow import _web_batch

    tick(Fake())
    tick(Fake(), True)
    monkeypatch.setattr(
        _web_batch,
        "_verify",
        lambda path, seconds: hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    original = BatchStore.save

    def fail_last(self, record, **kwargs):
        if record["steps"][0]["status"] == "completed":
            raise KeyboardInterrupt
        return original(self, record, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(BatchStore, "save", fail_last)
        with pytest.raises(KeyboardInterrupt):
            tick(Fake(), True)
    page = Fake()
    assert tick(page, True)["status"] == "completed"
    assert not page.calls
    target = BatchStore("test", "project", "episode").path.with_suffix(".mp4")
    target.unlink()
    assert tick(page, True)["status"] == "completed"
    assert page.calls == ["download"]
    target.write_bytes(b"foreign")
    assert tick(page, True)["steps"][0]["phase"] == "file_conflict"
    assert target.read_bytes() == b"foreign" and page.calls == ["download"]


def test_project_must_match_store():
    store = BatchStore("test", "different", "episode")
    page = Fake()
    with pytest.raises(ValidationError):
        asyncio.run(run(WebDriver(page, 30), store, "project", [STEP], False, None, 30))
    assert not page.calls and not store.path.exists()


def test_process_pause_marker_survives_new_interpreter(tmp_path):
    PauseStore("test").record("risk")
    child = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "exit-before-receipt"],
        capture_output=True,
        text=True,
    )
    assert child.returncode == 1 and "RiskChallengedError" in child.stderr
    assert not (tmp_path / "clicks").exists()


def test_exit_after_reservation_before_click(tmp_path):
    child = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "exit-before-click"]
    )
    assert child.returncode == 70 and not (tmp_path / "clicks").exists()
    page = Fake()
    state = tick(page, True)
    assert state["status"] == "uncertain" and not page.calls
    assert state["budget"]["estimated_committed"] == 30


if __name__ == "__main__":
    if not os.environ.get("GFLOW_HOME") or os.environ.get("GFLOW_STATS") != "0":
        raise SystemExit("Run this subprocess from pytest only.")
    tick(Fake(sys.argv[1]))
    os._exit(72)


@pytest.mark.parametrize("case", ["lost", "normal"])
def test_second_key_cannot_bypass_unresolved_web_plan(case):
    tick(Fake(case))
    original = BatchStore("test", "project", "episode")
    for version, reopen in [(1, False), (2, True)]:
        with exclusive(original.path):
            status = original.cancel(version, reopen)
        assert status["budget"]["estimated_committed"] == 30
        assert status["steps"][0]["status"] == (
            "uncertain" if case == "lost" else "running"
        )
        page = Fake()
        with pytest.raises(GFlowError, match="existing web"):
            tick(page, key="new")
        assert not page.calls
    other = BatchStore("test", "unrelated", "new")
    with exclusive(other.path):
        state = asyncio.run(
            run(WebDriver(Fake(), 30), other, "unrelated", [STEP], False, None, 30)
        )
    assert state["status"] == "running"


@pytest.mark.parametrize("failure", [TimeoutError, RiskChallengedError])
def test_prepare_failure_is_not_a_charge(failure):
    class Failing(Fake):
        async def prepare(self, *args):
            raise failure("private example")

    page = Failing()
    with pytest.raises(GFlowError) as error:
        tick(page)
    assert error.value.charged == "no" and error.value.next_action == "wait"
    assert "private" not in str(error.value)
    assert not page.calls and not BatchStore("test", "project", "episode").path.exists()
    assert PauseStore("test").active() == (
        "risk" if failure is RiskChallengedError else None
    )


def test_short_write_stops_before_click_and_preserves_checkpoint(monkeypatch):
    from gflow import paths

    class Incomplete:
        def __getattr__(self, name):
            return getattr(os, name)

        def write(self, fd, data):
            return os.write(fd, data[:16])

    tick(Fake())
    original = BatchStore("test", "project", "episode")
    before = original.path.read_bytes()
    monkeypatch.setattr(paths, "os", Incomplete())
    with pytest.raises(GFlowError):
        tick(Fake(), True)
    assert original.path.read_bytes() == before
    other = BatchStore("test", "other", "new")
    fake = Fake()
    with exclusive(other.path), pytest.raises(GFlowError):
        asyncio.run(run(WebDriver(fake, 30), other, "other", [STEP], False, None, 30))
    assert fake.calls == ["prepare"]
    assert not other.path.exists()


def test_sdk_new_key_blocked_and_old_completion_cannot_clear_current_guard(monkeypatch):
    from gflow import _web_batch

    monkeypatch.setattr(
        _web_batch,
        "_verify",
        lambda path, seconds: hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    for resume in (False, True, True):
        state = tick(Fake(), resume)
    assert state["status"] == "completed"
    tick(Fake("lost"), key="lost")
    assert tick(Fake(), True)["status"] == "completed"
    other = BatchStore("test", "project", "third")
    with exclusive(other.path), pytest.raises(GFlowError, match="existing web"):
        asyncio.run(run(Driver(), other, "project", [STEP], False, None, 30))
    assert not other.path.exists()


def test_crash_after_publication_before_project_release(monkeypatch):
    from gflow import _web_batch

    monkeypatch.setattr(
        _web_batch,
        "_verify",
        lambda path, seconds: hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    tick(Fake())
    tick(Fake(), True)

    def crash(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(_web_batch, "_finish", crash)
        with pytest.raises(KeyboardInterrupt):
            tick(Fake(), True)
    page = Fake()
    with pytest.raises(GFlowError, match="existing web"):
        tick(page, key="next")
    assert tick(page, True)["status"] == "completed"
    assert not page.calls
    assert tick(page, key="next")["status"] == "running"


def test_post_save_pause_does_not_imply_a_click(monkeypatch):
    original = BatchStore.save

    def pause(self, record, **kwargs):
        original(self, record, **kwargs)
        PauseStore(self.profile).record("risk")

    monkeypatch.setattr(BatchStore, "save", pause)
    page = Fake()
    with pytest.raises(RiskChallengedError) as error:
        tick(page)
    assert error.value.charged == "no" and error.value.next_action == "wait"
    assert page.calls == ["prepare"]
    assert tick(page, True)["budget"]["estimated_committed"] == 30


@pytest.mark.parametrize("inputs", [{"refs": [END, START]}, {"base_image": START, "refs": [END]}])
def test_web_still_never_adopts_reference_as_output(inputs):
    shot = dict(step_id="key", op="generate_image", model="3", aspect_ratio="9:16",
                prompt="offline", **inputs)
    page = Fake("duplicate")
    result = tick(page, step=shot)
    assert result["status"] == "uncertain"
    assert result["budget"]["entries"][0]["model_key"] == "3"
    assert tick(page, True, step=shot)["steps"][0]["media_ids"] == []
    assert page.calls == ["prepare", "click"]


def test_web_single_frame_output_checks_selected_length(monkeypatch):
    from gflow import _web_batch

    monkeypatch.setattr(_web_batch, "inspect_media", lambda p: dict(
        kind="video", width=720, height=1280, duration_seconds=10))
    shot = dict(STEP, duration=13)
    del shot["end_frame"]
    page = Fake()
    tick(page, step=shot)
    tick(page, True, step=shot)
    assert tick(page, True, step=shot)["steps"][0]["phase"] == "invalid_artifact"
    assert page.calls.count("click") == 1
