"""Shrink-only size and complexity gate for src/ (issue #18).

Two rules, both measured against ``scripts/ci/size_baseline.json``:

1. File length: a ``.py`` file under ``src/`` may not exceed ``max_lines``. Files that
   already did when the gate was introduced are listed in ``files`` with their length
   at that time; they may shrink but never grow.
2. Complexity: no function may exceed ruff's McCabe ``C901`` limit (``max_complexity``)
   unless it is listed in ``complex_functions``. Listed functions may be simplified, but
   new offenders fail.

Run ``python scripts/ci/check_size.py --update`` after shrinking something to lock in
the improvement (the baseline only ever gets tighter: --update never raises a limit).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
BASELINE = Path(__file__).with_name("size_baseline.json")
_C901_RE = re.compile(r"^(?P<path>[^:]+):\d+:\d+: C901 `(?P<name>[^`]+)` is too complex")


def count_lines(src: Path = SRC) -> dict[str, int]:
    return {
        p.relative_to(ROOT).as_posix(): len(p.read_text(encoding="utf-8").splitlines())
        for p in sorted(src.rglob("*.py"))
    }


def complex_functions(max_complexity: int) -> set[str]:
    ruff = shlex.split(os.environ.get("RUFF", "ruff"))
    proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [
            *ruff, "check", str(SRC.relative_to(ROOT)), "--select", "C901",
            "--config", f"lint.mccabe.max-complexity={max_complexity}",
            "--output-format", "concise", "--no-cache", "--exit-zero",
        ],
        cwd=ROOT, capture_output=True, text=True, check=True,
    )
    found: set[str] = set()
    for line in proc.stdout.splitlines():
        m = _C901_RE.match(line.strip())
        if m:
            found.add(f"{Path(m['path']).as_posix()}::{m['name']}")
    return found


def check(baseline: dict, lines: dict[str, int], complex_now: set[str]) -> list[str]:
    errors: list[str] = []
    max_lines = baseline["max_lines"]
    allowed = baseline.get("files", {})
    for path, n in sorted(lines.items()):
        limit = allowed.get(path, max_lines)
        if n > limit:
            why = f"baseline {limit}, may only shrink" if path in allowed else f"limit {max_lines}"
            errors.append(f"{path}: {n} lines ({why}). Split it instead of growing it.")
    for fn in sorted(complex_now - set(baseline.get("complex_functions", []))):
        errors.append(
            f"{fn}: McCabe complexity > {baseline['max_complexity']}. Extract helpers to simplify it."
        )
    return errors


def tightened(baseline: dict, lines: dict[str, int], complex_now: set[str]) -> dict:
    new = dict(baseline)
    new["files"] = {
        p: min(limit, lines[p])
        for p, limit in sorted(baseline.get("files", {}).items())
        if p in lines and lines[p] > baseline["max_lines"]
    }
    new["complex_functions"] = sorted(set(baseline.get("complex_functions", [])) & complex_now)
    return new


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--update", action="store_true", help="Tighten the baseline to the current state.")
    args = ap.parse_args()
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    lines = count_lines()
    complex_now = complex_functions(baseline["max_complexity"])
    errors = check(baseline, lines, complex_now)
    if args.update:
        if errors:
            print("Refusing to --update while the gate fails:", *errors, sep="\n  ", file=sys.stderr)
            return 1
        BASELINE.write_text(json.dumps(tightened(baseline, lines, complex_now), indent=2) + "\n")
        print(f"Tightened {BASELINE.relative_to(ROOT)}")
        return 0
    if errors:
        print("Size/complexity gate failed:", *errors, sep="\n  ", file=sys.stderr)
        return 1
    stale = tightened(baseline, lines, complex_now) != baseline
    print("Size/complexity gate passed." + (" Baseline can be tightened: run with --update." if stale else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
