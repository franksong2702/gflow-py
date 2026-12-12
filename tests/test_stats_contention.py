"""Offline CLI/MCP contention on the same profile, including first use."""

import multiprocessing
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from gflow import _stats as stats
from gflow.paths import get_profile_dir


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch, disable_usage_history):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.setenv("GFLOW_STATS", "1")


def submit(mid):
    row = dict(
        started=time.time(),
        source="cli",
        operation="generate_video",
        model="fast",
        count=1,
        aspect=None,
        resolution=None,
        seconds=8,
        refs=0,
        estimate=7,
        submitted=time.time(),
        outcome="running",
        reason=None,
        elapsed_ms=1,
    )
    stats.record("shared", row, {mid: "running"})


def finish(mid):
    stats.settle("shared", {mid: "completed"}, None)


def test_burst_cold_start():
    ids = [str(i) for i in range(50)]
    with ThreadPoolExecutor(24) as pool:
        list(pool.map(submit, ids))
        list(pool.map(finish, ids))
    # Submitters can return before the cold database even has a schema.
    # Wait only while the writer reports outstanding work.
    deadline = time.monotonic() + 5
    report = stats.report("shared")
    while report["pending_writes"] and time.monotonic() < deadline:
        report = stats.report("shared")
    assert report["pending_writes"] == report["dropped_writes"] == 0
    assert report["status"] == "ok"
    assert report["attempts"] == 50
    assert report["outcomes"] == {"completed": 50}
    assert report["credits"]["estimated_known"] == 350


def write_process(index, barrier):
    barrier.wait(timeout=15)
    for i in range(100):
        mid = f"{index}-{i}"
        submit(mid)
        stats.event("shared", "job_reused")
        finish(mid)
        time.sleep(0.01)
    assert stats.report("shared")["pending_writes"] == 0


def test_processes_share_one_file():
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    processes = [ctx.Process(target=write_process, args=(i, barrier)) for i in range(2)]
    try:
        for p in processes:
            p.start()
        for p in processes:
            p.join(25)
            assert p.exitcode == 0
        r = stats.report("shared")
        assert r["attempts"] == 200
        assert r["events"] == {"job_reused": 200}
        assert r["outcomes"] == {"completed": 200}
    finally:
        for p in processes:
            if p.is_alive():
                p.terminate()
                p.join(5)


def hold_writer(path, ready, release):
    with closing(sqlite3.connect(path)) as db:
        db.execute("BEGIN EXCLUSIVE")
        db.execute("DELETE FROM attempts")
        ready.set()
        release.wait(10)
        db.rollback()


def test_read_snapshot_and_deferred_settlement():
    submit("a")
    ctx = multiprocessing.get_context("spawn")
    ready, release = ctx.Event(), ctx.Event()
    path = get_profile_dir("shared") / "stats.sqlite3"
    p = ctx.Process(target=hold_writer, args=(path, ready, release))
    p.start()
    try:
        assert ready.wait(10)
        finish("a")
        r = stats.report("shared")
        assert r["status"] == "ok" and r["attempts"] == 1
        assert r["pending_writes"] == 1 and r["advice"]
    finally:
        release.set()
        p.join(12)
    assert p.exitcode == 0
    assert stats.report("shared")["outcomes"] == {"completed": 1}


def test_dropped_write_warning_is_local_to_profile():
    path = get_profile_dir("shared") / "stats.sqlite3"
    path.write_bytes(b"broken")
    stats.event("shared", "cooldown")
    assert stats.report("shared")["dropped_writes"] == 1
    path.unlink()
    submit("a")
    r = stats.report("shared")
    assert r["attempts"] == 1 and r["dropped_writes"] == 1
    assert any("incomplete" in hint for hint in r["advice"])
    assert stats.report("other")["dropped_writes"] == 0


def test_recreate_database_and_disable(monkeypatch):
    submit("a")
    path = get_profile_dir("shared") / "stats.sqlite3"
    path.unlink()
    submit("b")
    assert stats.report("shared")["attempts"] == 1
    monkeypatch.setenv("GFLOW_STATS", "0")
    submit("c")
    finish("b")
    assert stats.report("shared")["status"] == "disabled"
    monkeypatch.setenv("GFLOW_STATS", "1")
    assert stats.report("shared")["outcomes"] == {"running": 1}


def test_upgrade_preserves_history_and_prunes_expired():
    path = get_profile_dir("shared") / "stats.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(stats._SCHEMA)
        db.executemany(
            "INSERT INTO events VALUES(?,?,NULL)",
            [(1, "expired"), (time.time(), "cooldown")],
        )
        db.commit()
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    submit("a")
    assert stats.report("shared")["events"] == {"cooldown": 1}
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 1
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def _drained_report():
    # The stats writer can outlive both submit() and the first bounded report().
    deadline = time.monotonic() + 5
    result = stats.report("shared")
    while result["pending_writes"] and time.monotonic() < deadline:
        result = stats.report("shared")
    assert result["pending_writes"] == 0
    return result


def test_permanent_lock_counts_drop_without_retrying_generation():
    submit("a")
    assert _drained_report()["dropped_writes"] == 0
    path = get_profile_dir("shared") / "stats.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute("BEGIN IMMEDIATE")
        finish("a")
        result = _drained_report()
        assert result["dropped_writes"] == 1
        assert result["outcomes"] == {"running": 1}
        assert "incomplete" in result["advice"][0]
    finish("a")
    result = _drained_report()
    assert result["dropped_writes"] == 1
    assert result["outcomes"] == {"completed": 1}


def test_first_report_waits_for_schema_without_delaying_risk_event(monkeypatch):
    import threading

    path = get_profile_dir("shared") / "stats.sqlite3"
    writer = stats._writer(path)
    commit = writer._commit
    created = threading.Event()
    release = threading.Event()

    def slow(write):
        path.touch(mode=0o600)
        created.set()
        assert release.wait(5)
        commit(write)

    monkeypatch.setattr(writer, "_commit", slow)
    stats.event("shared", "paused_risk")
    assert created.wait(5)
    timer = threading.Timer(0.15, release.set)
    timer.start()
    try:
        result = stats.report("shared")
        assert result["status"] == "ok"
        assert result["events"] == {"paused_risk": 1}
        assert result["pending_writes"] == result["dropped_writes"] == 0
    finally:
        release.set()
        timer.join()


def test_cli_final_observation_survives_slow_commit_before_exit(monkeypatch):
    writer = stats._writer(get_profile_dir("shared") / "stats.sqlite3")
    stats.workflow("shared", "run", "cli", "started", start=True)
    commit = writer._commit

    def slow(write):
        time.sleep(0.15)
        commit(write)

    monkeypatch.setattr(writer, "_commit", slow)
    stats.workflow("shared", "run", "cli", "stopped")
    # A separate reader cannot wait on this process's daemon queue after CLI exit.
    with closing(sqlite3.connect(writer.path)) as db:
        assert db.execute("SELECT state FROM workflows").fetchone() == ("stopped",)
