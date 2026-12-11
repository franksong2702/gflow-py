"""Version single-source check and `gflow` command-collision detection (issue #19)."""

from __future__ import annotations

import os
import re
import stat
import sys
import tomllib
from pathlib import Path

import pytest

import gflow
from gflow._cmdcheck import check_gflow_command

ROOT = Path(__file__).resolve().parents[1]


def test_version_is_consistent_across_pyproject_init_lock_and_changelog() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version = pyproject["project"]["version"]
    assert gflow.__version__ == version
    lock = (ROOT / "uv.lock").read_text(encoding="utf-8")
    assert f'name = "gflow-py"\nversion = "{version}"' in lock
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert re.search(rf"^## \[{re.escape(version)}\]", changelog, re.M), "add a CHANGELOG section for this version"


def test_gflow_py_alias_points_at_same_entry_point() -> None:
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["scripts"]
    assert scripts["gflow-py"] == scripts["gflow"] == "gflow.cli.main:cli"


def _fake_script(directory: Path, body: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    exe = directory / "gflow"
    exe.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)


@pytest.mark.skipif(os.name == "nt", reason="text entry-point scripts are POSIX-only")
def test_detects_gflow_cli_owning_the_command(tmp_path: Path) -> None:
    _fake_script(tmp_path / "bin", "from gflow_cli.cli import main\nmain()")
    report = check_gflow_command(path_env=str(tmp_path / "bin"))
    assert report["gflow_on_path"].endswith("gflow")
    assert "gflow-cli" in report["gflow_command_conflict"]


@pytest.mark.skipif(os.name == "nt", reason="text entry-point scripts are POSIX-only")
def test_no_conflict_for_our_own_script(tmp_path: Path) -> None:
    _fake_script(tmp_path / "bin", "from gflow.cli.main import cli\ncli()")
    report = check_gflow_command(path_env=str(tmp_path / "bin"))
    assert "gflow_command_conflict" not in report


def test_no_gflow_on_path(tmp_path: Path) -> None:
    assert check_gflow_command(path_env=str(tmp_path)) == {"gflow_on_path": None}


def test_mcp_docs_resources_serve_real_docs_not_fallback(tmp_path: Path, monkeypatch) -> None:
    from gflow.mcp import server

    for name in ("CONNECTOR.md", "MCP_CONNECTOR_LIMITS.md"):
        text = server._read_bundled_doc(name)
        assert text == (ROOT / "docs" / name).read_text(encoding="utf-8")
        assert text != server.SERVER_INSTRUCTIONS
    assert server._read_bundled_doc("NOPE.md") == server.SERVER_INSTRUCTIONS


def test_wheel_bundles_mcp_docs() -> None:
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    forced = cfg["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert forced["docs/CONNECTOR.md"] == "gflow/mcp/_docs/CONNECTOR.md"
    assert forced["docs/MCP_CONNECTOR_LIMITS.md"] == "gflow/mcp/_docs/MCP_CONNECTOR_LIMITS.md"
