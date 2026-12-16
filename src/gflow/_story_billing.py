"""Check independently observed activity locally. No browser or billing access."""
from __future__ import annotations

import json
from pathlib import Path
import time

from ._batch import Row, digest
from .exceptions import ValidationError


def _check(ok: object) -> None:
    if not ok:
        raise ValidationError("Cannot match Flow activity to verified shots. Stop and reconcile.",
                              retriable=False, charged="maybe", next_action="reconcile")


def _validate_entry(observation: Row, shot: Row, cost: int, earliest: int, now: int) -> int:
    _check(set(observation) == {"before", "after", "entries", "from", "until"})
    _check(all(type(observation[k]) is int and observation[k] >= 0
               for k in ("before", "after", "from", "until")))
    start, end = observation["from"], observation["until"]
    _check(earliest <= start <= shot["dispatch_ms"] <= end <= now)
    _check(observation["before"] - observation["after"] == cost)
    entries = observation["entries"]
    _check(isinstance(entries, list) and len(entries) == 1)
    entry = entries[0]
    _check(set(entry) == {"time", "category", "amount"} and entry["category"] == "Google Flow")
    _check(type(entry["time"]) is int and shot["dispatch_ms"] // 1000 <= entry["time"] // 1000 and start <= entry["time"] <= end)
    _check(type(entry["amount"]) is int and entry["amount"] == -cost)
    return end


def reconcile(data: Row, source: Path, count: int) -> tuple[int, ...]:
    """Match disjoint per-shot windows. Never infer charges from a quote or balance alone."""
    try:
        _check(source.is_file() and source.stat().st_size <= 1024*1024)
        evidence = json.loads(source.read_text(encoding="utf-8"))
        _check(set(evidence) == {"schema", "observations"} and evidence["schema"] == "gflow.activity/1")
        rows = evidence["observations"]
        _check(isinstance(rows, list) and len(rows) == count)
        previous = data.get("activity_hashes", [])
        fingerprints = [digest(row) for row in rows]
        _check(fingerprints[:len(previous)] == previous)
        now = time.time_ns() // 1_000_000
        earliest = 0
        for i, observation in enumerate(rows):
            if i:
                _check(rows[i-1]["after"] == observation["before"])
            earliest = _validate_entry(observation, data["shots"][i], data["prices"][i], earliest, now) + 1
        data["activity_hashes"] = fingerprints
        return tuple(-r["entries"][0]["amount"] for r in rows)
    except (ValueError, KeyError, OSError, TypeError, IndexError, RecursionError) as exc:
        raise ValidationError("Unreadable or incomplete credit evidence. Stop and reconcile.",
                              retriable=False, charged="maybe", next_action="reconcile") from exc
