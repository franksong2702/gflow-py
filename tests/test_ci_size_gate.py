"""Unit tests for the shrink-only size/complexity gate (scripts/ci/check_size.py)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _gate():
    spec = importlib.util.spec_from_file_location("gflow_ci_check_size", ROOT / "scripts/ci/check_size.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


BASE = {
    "max_lines": 100,
    "max_complexity": 10,
    "files": {"src/big.py": 150},
    "complex_functions": ["src/a.py::legacy"],
}


def test_passes_at_baseline() -> None:
    assert _gate().check(BASE, {"src/big.py": 150, "src/a.py": 90}, {"src/a.py::legacy"}) == []


def test_baselined_file_may_not_grow() -> None:
    errs = _gate().check(BASE, {"src/big.py": 151}, set())
    assert len(errs) == 1 and "src/big.py" in errs[0]


def test_new_file_over_limit_fails() -> None:
    errs = _gate().check(BASE, {"src/new.py": 101}, set())
    assert len(errs) == 1 and "limit 100" in errs[0]


def test_new_complex_function_fails() -> None:
    errs = _gate().check(BASE, {}, {"src/a.py::legacy", "src/a.py::fresh"})
    assert errs == [errs[0]] and "src/a.py::fresh" in errs[0]


def test_tightened_only_ever_shrinks() -> None:
    new = _gate().tightened(BASE, {"src/big.py": 120}, set())
    assert new["files"] == {"src/big.py": 120}
    assert new["complex_functions"] == []
    # Once a file drops under max_lines it leaves the allow-list entirely.
    assert _gate().tightened(BASE, {"src/big.py": 80}, set())["files"] == {}


def test_real_baseline_is_well_formed() -> None:
    import json

    data = json.loads((ROOT / "scripts/ci/size_baseline.json").read_text(encoding="utf-8"))
    assert data["max_lines"] > 0 and data["max_complexity"] > 0
    assert all(n > data["max_lines"] for n in data["files"].values())
