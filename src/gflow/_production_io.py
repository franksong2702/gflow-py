"""One-shot adapter for production plans. No alternative transport or automatic retries."""

from __future__ import annotations

import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import time
from typing import TYPE_CHECKING

from . import _extension_host as bridge, _pacing
from ._batch import Row, digest
from ._batch_budget import release_unsubmitted
from ._batch_lock import exclusive
from ._extension_generation import Shot, uncertain
from ._mcp_pause import check_profile
from ._story_billing import record_debit, recover_debit
from ._story_bridge import asset_name, png_digest
from ._storyboard import Board, download_dir, file_hash, publish, read_png, require
from ._web_batch import _finish, _guard, _owner, _valid_id, _verify, check_new_batch
from .exceptions import GFlowError, RiskChallengedError, ValidationError

if TYPE_CHECKING:
    from ._production import Production


def _png(row: Row) -> bytes:
    path = Path(row["path"])
    require(file_hash(path) == row["sha256"])
    if path.suffix == ".png":
        return read_png(path)
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "reference.png"
        try:
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-protocol_whitelist",
                    "file",
                    "-f",
                    "image2",
                    "-pattern_type",
                    "none",
                    "-i",
                    str(path),
                    "-frames:v",
                    "1",
                    str(out),
                ],
                timeout=60,
                check=True,
                capture_output=True,
            )
        except subprocess.SubprocessError as exc:
            raise ValidationError("Cannot prepare the approved JPEG.") from exc
        return read_png(out)


def _upload(p: Production, name: str) -> tuple[str, str]:
    frame = p.chosen(name)
    require(frame["state"] == "approved" and frame["settled"])
    data = _png(frame)
    sha = png_digest(data)
    uploads = p.data.setdefault("uploads", {})
    if sha not in uploads:
        _pacing.wait_for_slot(lambda: check_profile(p.profile, render=True))
        uploads[sha] = None
        p.save()
        reply = bridge.control(p.profile, p.project, "upload", sha=sha, data=data)
    elif not uploads[sha]:
        reply = bridge.control(p.profile, p.project, "lookup", sha=sha)
    else:
        return asset_name(sha), uploads[sha]
    require(_valid_id(reply["media"]) and reply["media"] not in uploads.values())
    uploads[sha] = reply["media"]
    p.save()
    return asset_name(sha), reply["media"]


def _assets(p: Production, step: Row) -> tuple[list[str], list[str]]:
    if "frames" in step:
        pairs = [_upload(p, k) for k in step["frames"]]
        return [t[0] for t in pairs], [t[1] for t in pairs]
    names = step["references"]
    ids = bridge.control(p.profile, p.project, "references", names=names)["ids"]
    for name, media in zip(names, ids, strict=True):
        require(p.data["inputs"].setdefault(name, media) == media, "A reference changed identity.")
    p.save()
    return names, ids


def _quote(p: Production, spec: Row) -> Row:
    reply = bridge.request(p.profile, p.project, spec["assets"], spec["duration"], story_ids=spec["ids"])
    price = reply["estimated_credits"]
    require(
        reply["submitted"] is False and reply.get("quote_id") and type(price) is int and 0 <= price < 2**53
    )
    return reply


def prepare(p: Production, key: str) -> Row:
    step = p.steps[key]
    names, ids = _assets(p, step)
    spec = dict(
        assets=names,
        ids=ids,
        duration=step.get("seconds"),
        prompt=p.data["prompts"].get(key, step["prompt"]),
        tag=secrets.token_hex(16),
    )
    price = _quote(p, spec)["estimated_credits"]
    version = 1 + sum(a["id"] == key for a in p.data["attempts"])
    return dict(
        id=key, version=version, review=step["review"], seconds=spec["duration"], price=price, spec=spec
    )


def _board(p: Production, row: Row) -> Board:
    spec = row["spec"]
    video = dict(
        step=row["id"],
        assets=spec["assets"],
        hashes=spec["ids"],
        duration=row["seconds"],
        output=row["path"],
        prompt=spec["prompt"],
    )
    board = Board(p.profile, p.project, row["child"], {}, [video])
    board.data.update(
        tags=[spec["tag"]],
        prices=[row["price"]],
        cap=row["price"],
        uploads={i: i for i in spec["ids"]},
        activity_hashes=[],
        final_output=row["path"],
    )
    return board


def _unique(p: Production, media: str, checksum: str) -> None:
    require(_valid_id(media) and media not in p.latest()["spec"]["ids"])
    require(
        all(a.get("media") != media and a.get("sha256") != checksum for a in p.data["attempts"][:-1]),
        "Another take owns this result.",
    )


def _settlement(p: Production, row: Row) -> Row:
    return dict(
        shots=[dict(dispatch_ms=row["dispatch_ms"], hash=row["sha256"], media=row["media"])],
        prices=[row["price"]],
        activity_hashes=[],
    )


def _settle(p: Production, row: Row, activity: Path | None = None) -> None:
    check_profile(p.profile, render=True)
    data = _settlement(p, row)
    if activity:
        recover_debit(row["child"], data, activity, 1)
    else:
        evidence = bridge.control(p.profile, p.project, "billing-end", nonce=row["nonce"])
        record_debit(row["child"], data, 0, evidence, time.time_ns() // 1_000_000)
    second = data["shots"][0]["debit_second"]
    require(second > max((a.get("debit_second", 0) for a in p.data["attempts"][:-1]), default=0))
    row.update(
        debit_second=second,
        receipt=data["activity_hashes"][0],
        manual_debit=bool(activity),
        settled=True,
        state="review",
    )
    p.save()


def _video(p: Production, board: Board, row: Row) -> None:
    board.advance_checked(0)
    result = board.data["shots"][0]
    _unique(p, result["media"], result["hash"])
    require(all(a.get("editor") != result["editor"] for a in p.data["attempts"][:-1]))
    row.update(media=result["media"], sha256=result["hash"], editor=result["editor"], state="reconcile")
    p.save()


def _send(p: Production, row: Row, board: Board, quote: Row) -> None:
    task = board.task(0)
    shot = Shot(p.profile, task)
    require(not shot.store.load() and not os.path.lexists(board.path))
    row["dispatch_ms"] = time.time_ns() // 1_000_000
    board.data["shots"][0].update(intent=True, dispatch_ms=row["dispatch_ms"])
    p.save()
    board.save()
    try:
        bridge.generate(p.profile, quote_id=quote["quote_id"], **task)
    except ValidationError as exc:
        if exc.charged == "no" and not shot.store.load() and not _owner(shot.store):
            _release(p, shot, "Host rejected before reservation")
        raise
    status = shot.status(True)
    require(status["click_reported"])
    row.update(click_id=status["click_id"])
    p.save()
    if row["seconds"] is None:
        record = shot.store.load()
        if not record:
            raise uncertain()
        receipt = record["steps"][0]
        row.update(state="archive", receipt_ids=receipt["media_ids"], path=None)
        p.save()
    else:
        _video(p, board, row)


def dispatch(p: Production, entry: Row, approval: str, cap: int) -> None:
    require(shutil.which("ffmpeg") and shutil.which("ffprobe") and download_dir().is_dir())
    p.root.mkdir(exist_ok=True, mode=0o700)
    child = digest([p.identity, entry["id"], entry["version"]])
    path = p.root / (entry["id"] + "-v" + str(entry["version"]) + ".mp4")
    require(not os.path.lexists(path))
    row = dict(
        entry,
        child=child,
        path=str(path),
        state="stop",
        approval=approval,
        cap=cap,
        nonce=secrets.token_hex(16),
        settled=False,
    )
    board = _board(p, row)
    Shot(p.profile, board.task(0))
    with exclusive(board.path):
        quote = _quote(p, entry["spec"])
        if quote["estimated_credits"] != entry["price"]:
            p.data.update(approved=None, offer=None, prepared=[])
            p.save()
            raise ValidationError("Price changed. Stop and reapprove.")
        _pacing.wait_for_slot(lambda: check_profile(p.profile, render=True), take=False)
        check_new_batch(p.store)
        if entry["price"]:
            require(board.control("billing-start", nonce=row["nonce"])["state"] == "baseline")
        p.data["attempts"].append(row)
        p.data["current"] = entry["id"]
        p.data["prepared"].pop(0)
        if not p.data["prepared"]:
            p.data.pop("offer")
        try:
            _send(p, row, board, quote)
            if not row["price"]:
                row.update(settled=True, free_quote=True)
                if row["seconds"]:
                    row["state"] = "review"
                p.save()
            elif row["seconds"]:
                _settle(p, row)
        except RiskChallengedError as exc:
            exc.charged, exc.next_action = "maybe", "stop"
            raise
        except (OSError, GFlowError, KeyError, TypeError, ValueError) as exc:
            if row["state"] == "not_submitted":
                raise
            raise uncertain() from exc


def _copy_image(p: Production, row: Row, original: Path, media: str) -> None:
    checksum = file_hash(original)
    _unique(p, media, checksum)
    suffix = ".png" if _verify(original, None) == "image/png" else ".jpg"
    target = p.root / (row["id"] + "-v" + str(row["version"]) + suffix)
    with tempfile.NamedTemporaryFile(dir=p.root, suffix=suffix) as tmp:
        with original.open("rb") as source:
            shutil.copyfileobj(source, tmp)
        tmp.flush()
        os.fsync(tmp.fileno())
        require(file_hash(Path(tmp.name)) == checksum)
        if os.path.lexists(target):
            require(file_hash(target) == checksum)
        else:
            os.link(tmp.name, target)
    row.update(path=str(target), sha256=checksum, media=media)


def stopped_receipt(p: Production) -> Row | None:
    """Read durable child evidence even when the parent lost the native reply."""
    row = p.latest()
    shot = Shot(p.profile, _board(p, row).task(0))
    record = shot.store.load()
    if not record or record.get("cancelled"):
        return None
    status = shot.status(True)
    receipt = record["steps"][0]
    return dict(
        click_id=status["click_id"],
        reported=status["click_reported"],
        before_permit=receipt.get("before_permit", False),
        stopped_before_click=status["stopped_before_click"],
        receipt_ids=receipt["media_ids"],
        phase=receipt["phase"],
    )


def _validate_receipt(store, receipt: Row, click: str, media: str) -> None:
    require(receipt["click_id"] == click and _valid_id(media))
    require(not receipt.get("before_permit") and not receipt.get("stopped_before_click"))
    require(receipt["media_ids"] in ([], [media]) and receipt.get("candidate", media) == media)
    owner = _owner(store)
    if receipt["phase"] == "verified":
        require(receipt["media_ids"] == [media] and owner in (None, [store.identity, click]))
    else:
        require(receipt["phase"] in ("reconcile", "awaiting_result") and owner == [store.identity, click])


def _copy_clip(p: Production, board: Board, row: Row, original: Path, media: str) -> None:
    checksum = file_hash(original)
    _unique(p, media, checksum)
    _verify(original, row["seconds"])
    target = Path(row["path"])
    child = board.data["shots"][0]
    require(child.get("hash", checksum) == checksum and child.get("media", media) == media)
    child.update(media=media, hash=checksum)
    board.save()
    if target.exists():
        require(file_hash(target) == checksum)
    else:
        publish(original, target, row["seconds"], checksum)
    row.update(sha256=checksum, media=media)


def _adopt(p: Production, board: Board, row: Row, args: Row) -> None:
    shot = Shot(p.profile, board.task(0))
    store = shot.store
    media, click, original = args["media"], args["click_id"], args["original"]
    with exclusive(store.path), exclusive(store.path.parent / "web-profile"):
        shot.status(True)
        record = store.load()
        if not record or record.get("cancelled"):
            raise uncertain()
        receipt = record["steps"][0]
        _validate_receipt(store, receipt, click, media)
        checksum = file_hash(original)
        require(receipt.get("original_hash", checksum) == checksum)
        if row["seconds"]:
            _copy_clip(p, board, row, original, media)
        else:
            _copy_image(p, row, original, media)
        require(row["sha256"] == checksum)
        receipt.update(
            status="completed",
            phase="verified",
            media_ids=[media],
            reviewed=True,
            original_hash=row["sha256"],
        )
        record["revision"] += 1
        store.save(record, resolution=True)
        _finish(store, record)
        require(not _owner(store))
        row.update(
            manual_media=True,
            click_id=click,
            settled=row["price"] == 0,
            state="review" if not row["price"] else "reconcile",
        )
        p.save()


def archive(p: Production, args: Row) -> None:
    """Operator binds an original. This command cannot submit a generation."""
    row = p.latest()
    require(p.data["current"] == row["id"] == args["step"] and args["confirm_original"] is True)
    require(row["state"] in ("archive", "stop") and isinstance(args.get("original"), Path))
    require(row.get("click_id", args["click_id"]) == args["click_id"])
    interrupted = row["state"] == "stop"
    if interrupted:
        require(
            args.get("reviewer") == "producer" and (args.get("note") or "").strip(),
            "Require explicit producer confirmation after interruption.",
        )
        row["recovery_note"] = args["note"]
    board = _board(p, row)
    with exclusive(board.path):
        if row["seconds"]:
            board.load()
        _adopt(p, board, row, args)
    if not row["settled"] and not interrupted:
        _settle(p, row)


def recover(p: Production, args: Row) -> None:
    row = p.latest()
    require(row["state"] == "reconcile" and row["id"] == args["step"] and args["activity"])
    _settle(p, row, args["activity"])


def _release(p: Production, shot: Shot, note: str) -> None:
    # Same lock order as Shot.run. Close even an unstarted child so a delayed
    # native request can only replay the closed record, never obtain a permit.
    store = shot.store
    with exclusive(store.path), exclusive(store.path.parent / "web-profile"):
        record = store.load()
        guard = _guard(store)
        if record is None:
            require(guard is None and not os.path.lexists(store.path))
            record = shot.initial_record()
        else:
            shot.status(True)
        receipt = record["steps"][0]
        require(not record.get("cancelled") and not receipt.get("click_reported"))
        require(not receipt["media_ids"] and not receipt.get("candidate"))
        require(receipt.get("before_permit") is True or receipt.get("stopped_before_click") is True)
        require(guard in (None, ([store.identity, receipt["click_id"]], None)))
        if not receipt.get("voided"):
            require(receipt["phase"] == "reconcile" and receipt["status"] == "uncertain")
            require(guard or receipt.get("before_permit") is True)
            release_unsubmitted(record)
            receipt.update(status="failed", phase="closed_by_operator", voided=True)
            record["revision"] += 1
            store.save(record, resolution=True)
        _finish(store, record)
        require(not _owner(store))
        row = p.latest()
        row.update(
            state="not_submitted", path=None, release_note=note, billing_reset_required=bool(row["price"])
        )
        p.data.update(current=None, approved=None, offer=None, prepared=[])
        p.save()
    # Release host locks before sending a local-only message to the worker.
    if row["price"]:
        _clear_baseline(p, row)


def _clear_baseline(p: Production, row: Row) -> None:
    try:
        reply = bridge.control(p.profile, p.project, "billing-cancel", nonce=row["nonce"])
    except RiskChallengedError as exc:
        raise RiskChallengedError(
            "Paused during billing cleanup. Take already recorded as not_submitted. "
            "Stop and check status. Do not repeat void.",
            next_action="stop",
            details=exc.details,
        ) from exc
    except (GFlowError, OSError):
        return  # Disconnected. Leave the durable operator notice intact.
    if reply.get("state") == "cleared":
        row["billing_reset_required"] = False
        p.save()


def void(p: Production, args: Row) -> None:
    row = p.latest()
    require(row["state"] == "stop" and p.data["current"] == row["id"] == args["step"])
    require(args.get("reviewer") == "producer" and (args.get("note") or "").strip())
    require(args.get("confirm_no_charge") is True and not row.get("click_id"))
    _release(p, Shot(p.profile, _board(p, row).task(0)), args["note"])
