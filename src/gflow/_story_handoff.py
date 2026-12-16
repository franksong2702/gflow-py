"""Local snapshot only. No quote IDs, prompts, project links or permission to run."""
from pathlib import Path

from ._batch import BatchStore, Row, digest
from ._batch_lock import exclusive
from ._extension_generation import Shot
from ._mcp_pause import PauseStore, pause_state
from ._storyboard import Board, parse, require
from ._web_batch import _owner
from .exceptions import ValidationError


def _line(board: Board, i: int) -> Row:
    data, video = board.data, board.videos[i]
    row = data["shots"][i]
    price = data["prices"][i] if "prices" in data else None
    line = dict(step=video["step"], seconds=video["duration"], frames=len(video["assets"]),
                quoted=price, reserved=0, state="unstarted")
    if row.get("manual_debit"):
        line["manual_debit"] = True
    store = BatchStore(board.profile, board.project, digest([board.identity, i]), source="cli")
    record = store.load()
    if not record:
        require(not row, "Missing shot record. Stop and reconcile.")
        return line
    require("cap" in data and price is not None, "Missing approval checkpoint.")
    status = Shot(board.profile, board.task(i)).status(True)
    require(status["estimated_committed"] == price, "Reservation mismatch.")
    line.update(state="reconcile", reserved=price)
    if status["phase"] == "verified":
        media = record["steps"][0]["media_ids"]
        if row.get("media") and row.get("hash") and Path(video["output"]).is_file():
            require(media == [row["media"]] and row["media"] not in data["uploads"].values())
            line.update(state="verified", sha256=row["hash"])
    return line


def _snapshot(board: Board, key: str) -> Row:
    data = board.data
    lines = [_line(board, i) for i in range(len(board.videos))]
    verified = [line for line in lines if line["state"] == "verified"]
    require(len({line["sha256"] for line in verified}) == len(verified), "Duplicate original.")
    ids = [r["media"] for r in data["shots"] if r.get("media")]
    require(len(set(ids)) == len(ids), "Duplicate media.")
    paused, _ = pause_state(PauseStore(board.profile))
    pending = bool(_owner(BatchStore(board.profile, board.project, key)))
    prices = data.get("prices")
    if prices is not None:
        require(len(prices) == len(lines) and all(type(p) is int and p >= 0 for p in prices))
    uncertain = any(line["state"] == "reconcile" for line in lines) or None in data["uploads"].values()
    state = "review_plan" if prices is None else "review_budget"
    if len(verified) == len(lines):
        state = "files_verified"
    if paused or pending or uncertain:
        state = "stop"
    matched = len(data.get("activity_hashes", []))
    recoverable = None
    if data.get("final_output") and matched != len(verified):
        if (state != "stop" and matched + 1 == len(verified)
                and not any(data["shots"][len(verified):])):
            recoverable = len(verified)
        state = "stop"
    return dict(schema="gflow.story/1", activity_matches=matched, state=state, submitted=False, retry=False, paused=paused,
                recovery_shot=recoverable, project_pending=pending, shots=lines, cap=data.get("cap"), billing="observations_matched" if matched == len(lines) else "unknown",
                quoted_total=sum(prices) if prices is not None else None,
                reserved_total=sum(line["reserved"] for line in lines))


def handoff(profile: str, plan: Path, key: str) -> Row:
    try:
        project, sources, videos = parse(plan)
        board = Board(profile, project, key, sources, videos)
        with exclusive(board.path), exclusive(board.path.parent / "web-profile"):
            board.load()
            return _snapshot(board, key)
    except (OSError, TypeError, KeyError, IndexError, ValueError, AttributeError, RecursionError) as exc:
        raise ValidationError("Cannot verify storyboard. Stop and reconcile.") from exc


def check_activity(profile: str, plan: Path, key: str, activity: Path) -> Row:
    """Record local evidence digests without ever advancing the board."""
    from ._story_billing import reconcile, recover_debit

    try:
        project, sources, videos = parse(plan)
        board = Board(profile, project, key, sources, videos)
        with exclusive(board.path), exclusive(board.path.parent / "web-profile"):
            board.load()
            snap = _snapshot(board, key)
            if board.data.get("final_output"):
                count = board._completed_prefix()
                require(snap["recovery_shot"] == count, "No single outstanding debit to verify.")
                cost = recover_debit(board.identity, board.data, activity, count)
                board.save()
                return dict(submitted=False, retry=False, matched=count, recovered_shot=count,
                            observed_debit=cost, status="observations_matched")
            require(snap["state"] in ("review_budget", "files_verified"), "Stop and inspect the board.")
            count = board._completed_prefix()
            require(count, "No verified files to match.")
            costs = reconcile(board.data, activity, count)
            board.save()
            return dict(submitted=False, retry=False, matched=count, observed_total=sum(costs),
                        status="observations_matched")
    except (OSError, TypeError, KeyError, IndexError, ValueError, AttributeError, RecursionError) as exc:
        raise ValidationError("Cannot verify local evidence. Stop.") from exc
