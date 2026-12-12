"""Exercise process ownership without starting a transport or connecting to Flow."""
import asyncio
import sys

import pytest

from gflow.mcp import __main__ as entry
from gflow.mcp._singleton import server_lease, ServerBusyError


async def test_same_home_rejects_both_transports_before_job_load(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    jobs = tmp_path / "jobs.json"
    jobs.write_text('{"jobs": {}}')
    holder = await asyncio.create_subprocess_exec(
        sys.executable, "-c",
        "import sys; from gflow.mcp import __main__ as entry; "
        "entry._serve=lambda args: (print('ready',flush=True),sys.stdin.read()); "
        "entry.main(['--transport','stdio'])",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
    )
    calls = []
    monkeypatch.setattr(entry, "_serve", lambda args: calls.append(args.transport))
    try:
        assert holder.stdout
        assert await asyncio.wait_for(holder.stdout.readline(), 20) == b"ready\n"
        for transport in ("http", "stdio"):
            with pytest.raises(SystemExit, match="Only one gflow-mcp"):
                entry.main(["--transport", transport, "--profile", "other"])
        assert not calls
        assert jobs.read_text() == '{"jobs": {}}'
        with monkeypatch.context() as env:
            env.setenv("GFLOW_HOME", str(tmp_path / "separate"))
            entry.main(["--transport", "stdio"])
        assert calls == ["stdio"]
    finally:
        if holder.returncode is None:
            holder.kill()
        await holder.wait()
    entry.main(["--transport", "http"])
    assert calls == ["stdio", "http"]


def test_lock_survives_job_replacement_and_releases_on_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    with pytest.raises(RuntimeError, match="simulated"):
        with server_lease():
            new = tmp_path / "replacement"
            new.write_text("{}")
            new.replace(tmp_path / "jobs.json")
            with pytest.raises(ServerBusyError):
                with server_lease():
                    pytest.fail("second owner")
            with pytest.raises(ServerBusyError):
                entry.create_server(keepalive_interval=0)
            raise RuntimeError("simulated")
    with server_lease():
        assert (tmp_path / "jobs.json").read_text() == "{}"
