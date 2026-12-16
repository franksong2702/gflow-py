"""Explicit full-board authorization. Advance only after verified file and matching debit."""
from __future__ import annotations

import os
from pathlib import Path
import secrets
import shutil
import time

from ._batch import BatchStore, Row, digest
from ._batch_lock import exclusive
from ._extension_generation import uncertain, validate_shot
from ._mcp_pause import check_profile
from ._storyboard import Board, download_dir, parse, require
from ._story_export import export_story
from ._web_batch import check_new_batch
from .exceptions import GFlowError


def _paid(board: Board, i: int) -> None:
    check_profile(board.profile, render=True)
    check_new_batch(BatchStore(board.profile, board.project, board.identity))
    store = BatchStore(board.profile, board.project, digest([board.identity, i]), source="cli")
    require(store.load() is None, "Another attempt exists. Stop and reconcile.")
    nonce = secrets.token_hex(16)
    require(board.control("billing-start", nonce=nonce)["state"] == "baseline")
    board.advance_checked(i)
    row = board.data["shots"][i]
    try:
        check_profile(board.profile, render=True)
        evidence = board.control("billing-end", nonce=nonce)
        now = time.time_ns() // 1_000_000
        second = evidence["second"]
        require(evidence["state"] == "matched" and evidence["debit"] == board.data["prices"][i])
        require(row["dispatch_ms"] // 1000 <= second // 1000 <= now // 1000)
        require(not i or second > board.data["shots"][i-1]["debit_second"])
        row["debit_second"] = second
        board.data["activity_hashes"].append(digest([board.identity, i, row["media"], row["hash"], evidence]))
        board.save()
    except GFlowError as exc:
        exc.details.update(shot=i+1, completed=i+1)
        exc.retriable, exc.charged, exc.next_action = False, "maybe", "reconcile"
        raise


def _preflight(board: Board, approval: str, cap: int, output: Path) -> int:
    data = board.data
    require(data.get("tags") and "prices" in data, "Prepare with approved shot tags first.")
    summary = board.summary()
    require(summary["approval"] == approval and summary["total"] == cap == data.get("cap", cap))
    require(all(p > 0 for p in summary["prices"]), "Automatic settlement requires a visible debit.")
    require(output.suffix == ".mp4" and output.parent.is_dir() and not os.path.lexists(output))
    require(str(output) not in [v["output"] for v in board.videos])
    require(shutil.which("ffmpeg") and shutil.which("ffprobe") and download_dir().is_dir())
    for i in range(len(board.videos)):
        validate_shot(board.task(i, cap))
    completed = board._completed_prefix()
    require(not any(data["shots"][completed:]), "Unresolved attempt. Stop and reconcile.")
    require(len(data.get("activity_hashes", [])) == completed)
    require(all(r.get("debit_second") for r in data["shots"][:completed]))
    require(data.get("final_output", str(output)) == str(output))
    data.update(cap=cap, final_output=str(output))
    data.setdefault("activity_hashes", [])
    board.save()
    return completed


def produce(profile: str, plan: Path, key: str, approval: str, cap: int, output: Path) -> Row:
    try:
        project, sources, videos = parse(plan)
        output = output.absolute()
        require(not output.is_symlink())
        output = output.resolve()
        board = Board(profile, project, key, sources, videos)
        with exclusive(board.path):
            check_profile(profile, render=True)
            board.load()
            start = _preflight(board, approval, cap, output)
            for i in range(start, len(videos)):
                _paid(board, i)
        return dict(export_story(profile, plan, key, output), matched_credits=cap,
                    submitted=start < len(videos), submitted_count=len(videos)-start)
    except (OSError, KeyError, TypeError, IndexError, ValueError) as exc:
        raise uncertain() from exc
