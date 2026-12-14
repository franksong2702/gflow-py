"""Offline CLI/MCP contention on the same profile, including first use."""

import multiprocessing
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from _stats_support import settled_report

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
    report = settled_report("shared")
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
    settled_report("shared")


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
    settled_report("shared")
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
    assert settled_report("shared")["outcomes"] == {"completed": 1}


def test_dropped_write_warning_is_local_to_profile():
    path = get_profile_dir("shared") / "stats.sqlite3"
    path.write_bytes(b"broken")
    stats.event("shared", "cooldown")
    settled_report("shared", dropped=1)
    path.unlink()
    submit("a")
    r = settled_report("shared", dropped=1)
    assert r["attempts"] == 1 and r["dropped_writes"] == 1
    assert any("incomplete" in hint for hint in r["advice"])
    assert stats.report("other")["dropped_writes"] == 0


def test_recreate_database_and_disable(monkeypatch):
    submit("a")
    settled_report("shared")
    path = get_profile_dir("shared") / "stats.sqlite3"
    path.unlink()
    submit("b")
    assert settled_report("shared")["attempts"] == 1
    monkeypatch.setenv("GFLOW_STATS", "0")
    submit("c")
    finish("b")
    assert stats.report("shared")["status"] == "disabled"
    monkeypatch.setenv("GFLOW_STATS", "1")
    assert settled_report("shared")["outcomes"] == {"running": 1}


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
    assert settled_report("shared")["events"] == {"cooldown": 1}
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 1
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_permanent_lock_counts_drop_without_retrying_generation():
    submit("a")
    settled_report("shared")
    path = get_profile_dir("shared") / "stats.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute("BEGIN IMMEDIATE")
        finish("a")
        result = settled_report("shared", dropped=1)
        assert result["dropped_writes"] == 1
        assert result["outcomes"] == {"running": 1}
        assert "incomplete" in result["advice"][0]
    finish("a")
    result = settled_report("shared", dropped=1)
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


def test_final_snapshot_waits_for_delayed_commit(monkeypatch):
    import threading

    submit("a")
    assert settled_report("shared")["outcomes"] == {"running": 1}
    writer = stats._writer(stats._path("shared"))
    commit = writer._commit
    release = threading.Event()

    def delayed(write):
        assert release.wait(5)
        commit(write)

    monkeypatch.setattr(writer, "_commit", delayed)
    try:
        finish("a")
        snapshot = stats.report("shared")
        assert snapshot["pending_writes"] == 1
        assert snapshot["outcomes"] == {"running": 1}
    finally:
        release.set()
    assert settled_report("shared")["outcomes"] == {"completed": 1}


def test_initial_wal_probe_busy_then_single_write(monkeypatch):
    path = get_profile_dir("shared") / "stats.sqlite3"
    connect = sqlite3.connect
    probes = []
    writes = []
    with closing(connect(path)) as holder:
        holder.execute("BEGIN EXCLUSIVE")

        class Probe(sqlite3.Connection):
            def execute(self, sql, *args):
                if sql == "PRAGMA journal_mode":
                    probes.append(sql)
                try:
                    return super().execute(sql, *args)
                except sqlite3.OperationalError as exc:
                    assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
                    holder.rollback()
                    raise

        monkeypatch.setattr(sqlite3, "connect", lambda path, timeout: connect(path, timeout=0, factory=Probe))
        stats._Writer(path)._commit(lambda db: writes.append(1))
    assert len(probes) == 2 and writes == [1]


def test_busy_in_callback_never_replays_or_commits():
    path = get_profile_dir("shared") / "stats.sqlite3"
    writes = []

    def bad_write(db):
        writes.append(1)
        db.execute("INSERT INTO events VALUES(1,'job_reused',NULL)")
        exc = sqlite3.OperationalError("busy")
        exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise exc

    with pytest.raises(sqlite3.OperationalError):
        stats._Writer(path)._commit(bad_write)
    assert writes == [1]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM events").fetchone() == (0,)
