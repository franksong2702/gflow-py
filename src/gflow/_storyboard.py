"""Explicitly approved Chrome storyboards. No direct Flow transport or fallback."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import tempfile
import time

from . import _extension_host as bridge, _pacing
from ._batch import BatchStore, Row, digest
from ._batch_lock import exclusive
from ._extension_generation import Shot, uncertain, validate_shot
from ._mcp_pause import check_profile
from ._story_bridge import MAX_PNG, png_digest
from ._web_batch import _finish, _owner, _valid_id, _verify, check_new_batch
from .exceptions import GFlowError, ValidationError
from .paths import _atomic_write_json


def require(ok: object, message: str = "Unsupported storyboard. Check frames, paths and Omni settings.") -> None:
    if not ok:
        raise ValidationError(message)


def read_png(path: Path) -> bytes:
    require(path.is_file() and path.stat().st_size <= MAX_PNG)
    return path.read_bytes()


def _video(step: Row, inputs: dict, base: Path, project: str) -> Row:
    fixed = dict(model="omni", aspect="9:16", resolution="720p", count=1, wait=True, download=True)
    required = {"step_id", "op", "duration", "prompt", "output", "start_frame", *fixed}
    require(set(step) in (required, required | {"end_frame"}))
    require(all(type(step[k]) is type(v) and step[k] == v for k, v in fixed.items()))
    refs = [step[k] for k in ("start_frame", "end_frame") if k in step]
    require(all(r in inputs for r in refs))
    hashes = [inputs[r][0] for r in refs]
    names = [inputs[r][2] if len(inputs[r]) > 2 else "gf-" + inputs[r][0][:24] + ".png" for r in refs]
    require(type(step["duration"]) is int, "A video requires an explicit duration.")
    bridge.validate(project, names, step["duration"])
    validate_shot(dict(key=step["step_id"], assets=names, confirm=True, credits=0, cap=0, prompt=step["prompt"]))
    output = (base / step["output"]).absolute()
    require(output.suffix == ".mp4" and output.parent.is_dir() and not output.is_symlink())
    return dict(assets=names, hashes=hashes, prompt=step["prompt"], duration=step["duration"],
                output=str(output.resolve()), step=step["step_id"])


def parse(path: Path) -> tuple[str, dict, list[Row]]:
    plan = json.loads(path.read_text(encoding="utf-8"))
    require(set(plan) == {"project_id", "steps"} and _valid_id(plan["project_id"]))
    inputs: dict = {}
    videos: list[Row] = []
    keys: set[str] = set()
    for step in plan["steps"]:
        key = step["step_id"]
        require(key not in keys and re.fullmatch("[A-Za-z0-9_-]{1,96}", key))
        keys.add(key)
        if step["op"] == "upload_image":
            require(set(step) in ({"op", "step_id", "path"}, {"op", "step_id", "path", "gallery_id"}))
            source = path.parent / step["path"]
            entry = (png_digest(read_png(source)), source)
            if "gallery_id" in step:
                require(_valid_id(step["gallery_id"]))
                inputs["$"+key] = (*entry, source.name, step["gallery_id"])
            else:
                inputs["$"+key] = entry
        else:
            require(step["op"] == "generate_video")
            videos.append(_video(step, inputs, path.parent, plan["project_id"]))
    require(videos and len({v["output"] for v in videos}) == len(videos))
    require(len({v["prompt"] for v in videos}) == len(videos), "Use distinct prompts for tracking.")
    sources = {v[0]: v[1] if len(v) == 2 else v[1:] for v in inputs.values()}
    require(len(sources) == len(inputs), "Reuse one upload step for identical inputs.")
    require(set(sources) == {h for v in videos for h in v["hashes"]})
    return plan["project_id"], sources, videos


def file_hash(path: Path) -> str:
    require(path.is_file() and not path.is_symlink(), "Missing or unsafe original.")
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def publish(source: Path, target: Path, seconds: int, expected: str) -> None:
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".mp4") as tmp:
        with source.open("rb") as src:
            shutil.copyfileobj(src, tmp)
        tmp.flush()
        os.fsync(tmp.fileno())
        staged = Path(tmp.name)
        require(file_hash(staged) == expected, "Original changed during copy.")
        _verify(staged, seconds)
        os.link(staged, target)


def download_dir() -> Path:
    return Path(os.environ.get("GFLOW_CHROME_DOWNLOADS") or Path.home() / "Downloads").expanduser()


def original(media: str, since: int, title: str = "") -> Path:
    # Never guess based on download order, titles or file size.
    folder = download_dir()
    pattern = re.compile(r"(?<![a-z0-9])" + re.escape(media) + r"(?![a-z0-9])", re.I)
    short = re.compile(re.escape(title.replace(" ", "_")) + "_" + re.escape(media[:8]) + r"(?: \(\d+\))?", re.I)
    for _ in range(90):
        files = [p for p in folder.glob("*.mp4") if (pattern.search(p.stem) or (title and short.fullmatch(p.stem)))
                 and not p.is_symlink() and p.is_file() and p.stat().st_ctime_ns >= since]
        if files:
            require(len(files) == 1, "Multiple matching originals.")
            return files[0]
        time.sleep(1)
    raise ValidationError("No new MP4 bearing the verified media ID in Downloads. Inspect the download.")


class Board:
    def __init__(self, profile: str, project: str, key: str, sources: dict, videos: list[Row]):
        require(re.fullmatch("[A-Za-z0-9_-]{1,96}", key))
        self.profile, self.project = profile, project
        self.retry_files = False
        self.sources, self.videos = sources, videos
        self.identity = digest(["story-v1", profile, project, key])
        self.path = BatchStore(profile, project, key).path.parent / (self.identity + ".story")
        pinned = {sha: v[2] for sha, v in sources.items() if isinstance(v, tuple)}
        identity = digest([videos, pinned]) if pinned else digest(videos)
        self.data: Row = dict(plan=identity, uploads={}, shots=[{} for _ in videos])

    def load(self) -> None:
        if os.path.lexists(self.path):
            saved = json.loads(self.path.read_text())
            require(saved["checksum"] == digest([self.identity, saved["data"]]), "Damaged storyboard.")
            require(saved["data"]["plan"] == self.data["plan"], "Inputs changed. Do not replay this board.")
            self.data = saved["data"]
        for v, row in zip(self.videos, self.data["shots"], strict=True):
            target = Path(v["output"])
            if os.path.lexists(target):
                require(row.get("hash") and file_hash(target) == row["hash"],
                        "Existing output is not verified by this board. Refusing to overwrite or regenerate.")

    def save(self) -> None:
        _atomic_write_json(self.path, dict(data=self.data, checksum=digest([self.identity, self.data])), durable=True)

    def control(self, action: str, **kwargs) -> Row:
        return bridge.control(self.profile, self.project, action, **kwargs)

    def upload(self) -> None:
        table = self.data["uploads"]
        refs = {sha: v for sha, v in self.sources.items() if isinstance(v, tuple)}
        if refs and any(sha not in table for sha in refs):
            ids = self.control("references", names=[v[1] for v in refs.values()])["ids"]
            require(ids == [v[2] for v in refs.values()], "Gallery identity mismatch.")
            require(len(ids) == len(set(ids)), "Multiple inputs reference one image.")
            table.update(zip(refs, ids, strict=True))
            self.save()
        for sha, path in self.sources.items():
            if sha not in table or (self.retry_files and not table[sha]):
                data = read_png(path)
                require(png_digest(data) == sha)
                _pacing.wait_for_slot(lambda: check_profile(self.profile, render=True))
                table[sha] = None
                self.save()
                reply = self.control("upload", sha=sha, data=data)
            elif not table[sha]:
                reply = self.control("lookup", sha=sha)
            else:
                continue
            require(reply["media"] not in table.values())
            table[sha] = reply["media"]
            self.save()

    def quote(self, v: Row) -> Row:
        ids = [self.data["uploads"][h] for h in v["hashes"]]
        q = bridge.request(self.profile, self.project, v["assets"], v["duration"], story_ids=ids)
        require(q.get("quote_id"), "Missing stable gallery IDs.")
        price = q.get("estimated_credits")
        require(type(price) is int and 0 <= price < 2**53, "Invalid web price.")
        return q

    def prepare(self, tagged: bool = False) -> Row:
        if "tags" not in self.data:
            self.data["tags"] = [secrets.token_hex(16) for _ in self.videos] if tagged else []
            self.save()
        require(bool(self.data["tags"]) == tagged, "Cannot change tracking mode. Check --tag-prompts.")
        for i in range(len(self.videos)):
            require(len(self.prompt(i).encode()) <= 4096, "Prompt with tracking ID exceeds 4096 bytes.")
        check_new_batch(BatchStore(self.profile, self.project, self.identity))
        self.upload()
        if "prices" not in self.data:
            self.data["prices"] = [self.quote(v)["estimated_credits"] for v in self.videos]
            self.save()
        return self.summary()

    def summary(self) -> Row:
        prices = self.data["prices"]
        approval = digest([self.identity, self.data["plan"], self.data["uploads"], prices, self.data["tags"]])
        return dict(prices=prices, total=sum(prices), approval=approval, tagged=bool(self.data["tags"]), submitted=False)

    def prompt(self, index: int) -> str:
        text = self.videos[index]["prompt"]
        if self.data.get("tags"):
            return text + "\n[Shot ID: " + self.data["tags"][index] + "]"
        return text

    def task(self, index: int, cap: int | None = None) -> Row:
        v = self.videos[index]
        return dict(project=self.project, key=digest([self.identity, index]), assets=v["assets"],
                    story_ids=[self.data["uploads"][h] for h in v["hashes"]], prompt=self.prompt(index),
                    story_tag=self.data["tags"][index] if self.data.get("tags") else None,
                    duration=v["duration"], credits=self.data["prices"][index], cap=self.data["cap"] if cap is None else cap, confirm=True)

    def submit(self, index: int, task: Row, shot: Shot) -> None:
        row = self.data["shots"][index]
        if shot.store.load():
            shot.status(True)
            return
        require(not self.retry_files, "File recovery cannot start a new generation.")
        require(not row, "Submission checkpoint missing. Inspect the shot before continuing.")
        quote = self.quote(self.videos[index])
        require(quote["estimated_credits"] == task["credits"], "Web price changed. No click authorized.")
        _pacing.wait_for_slot(lambda: check_profile(self.profile, render=True), take=False)
        # A lost native reply can precede any observable host checkpoint.
        row.update(intent=True, dispatch_ms=time.time_ns() // 1_000_000)
        self.save()
        try:
            bridge.generate(self.profile, quote_id=quote["quote_id"], **task)
        except ValidationError as error:
            if error.charged == "no" and not shot.store.load():
                row.clear()
                self.save()
            raise

    def wait(self, media: str) -> None:
        for _ in range(120):
            if self.control("watch", media=media)["state"] == "ready":
                return
            time.sleep(5)
        raise ValidationError("Result still pending. Resume this board.")

    def _find_editor(self, index: int, media: str) -> None:
        for _ in range(90):
            reply = self.control("find", prompt=self.prompt(index), media=media)
            if reply["state"] == "pending":
                time.sleep(8)
                continue
            require(reply["state"] == "found" and reply.get("media") in (None, media),
                    "Result does not match the submitted shot.")
            require(reply["editor"] not in [r.get("editor") for r in self.data["shots"][:index]])
            self.data["shots"][index].update(title=reply["title"], editor=reply["editor"])
            self.save()
            return
        raise uncertain()

    def download(self, index: int, media: str) -> None:
        row, v = self.data["shots"][index], self.videos[index]
        target = Path(v["output"])
        if target.exists():
            require(row.get("hash") and file_hash(target) == row["hash"])
            return
        if "since" not in row or self.retry_files:
            if not row.get("editor"):
                self.wait(media)
            row["since"] = time.time_ns()
            self.save()
            if row.get("editor"):
                self.control("editor-download", title=row["title"], editor=row["editor"])
            else:
                self.control("original", media=media)
        src = original(media, row["since"], row.get("title", ""))
        checksum = file_hash(src)
        require(row.get("hash", checksum) == checksum)
        require(checksum not in [r.get("hash") for r in self.data["shots"][:index]], "Duplicate original.")
        _verify(src, v["duration"])
        row["hash"] = checksum
        self.save()
        publish(src, target, v["duration"], checksum)

    def advance(self, index: int) -> None:
        task = self.task(index)
        shot = Shot(self.profile, task)
        store = shot.store
        self.submit(index, task, shot)
        with exclusive(store.path), exclusive(store.path.parent / "web-profile"):
            record = store.load()
            if not record or record.get("cancelled"):
                raise uncertain()
            # Never start further browser work to guess a missing receipt.
            row = record["steps"][0]
            if row["phase"] not in ("awaiting_result", "verified") or len(row["media_ids"]) != 1:
                error = uncertain()
                error.details.update(click_id=row["click_id"], candidate=row.get("candidate"))
                raise error
            media = row["media_ids"][0]
            require(media not in self.data["uploads"].values(), "Input cannot be a result.")
            require(media not in [r.get("media") for r in self.data["shots"][:index]], "Reused result ID.")
            if row["phase"] != "verified":
                require(_owner(store) == [store.identity, row["click_id"]], "Missing shot guard.")
            if self.data.get("final_output") and not self.data["shots"][index].get("editor"):
                self._find_editor(index, media)
            self.download(index, media)
            row.update(status="completed", phase="verified")
            store.save(record)
            _finish(store, record)
            self.data["shots"][index]["media"] = media
            self.save()

    def advance_checked(self, i: int) -> None:
        try:
            check_profile(self.profile, render=True)
            self.advance(i)
        except (OSError, GFlowError) as cause:
            err = cause if isinstance(cause, GFlowError) else uncertain()
            err.details.update(shot=i+1, shot_key=digest([self.identity, i]), completed=i)
            if self.data["shots"][i].get("intent"):
                err.charged = "maybe"
                err.retriable = False
                err.next_action = "reconcile"
            raise err from None

    def run(self, approval: str, cap: int, activity: Path | None = None) -> Row:
        require("prices" in self.data, "Prepare and approve this storyboard first.")
        summary = self.summary()
        require(approval == summary["approval"] and summary["total"] <= cap == self.data.get("cap", cap),
                "Approval or cumulative budget mismatch.")
        require(shutil.which("ffprobe") and shutil.which("ffmpeg"), "Install FFmpeg before starting.")
        require(download_dir().is_dir(), "Check the Chrome Downloads directory.")
        for i in range(len(self.videos)):
            validate_shot(self.task(i, cap))
        completed = self._completed_prefix()
        from ._story_billing import reconcile
        require(not activity or not self.data.get("final_output"), "Use story-check for full-board billing recovery.")
        settled = reconcile(self.data, activity, completed) if activity else ()
        if 0 < completed < len(self.videos):
            require(len(settled) == completed, "Stop. Verify the previous charges before another shot.")
        self.data["cap"] = cap
        self.save()
        if completed < len(self.videos):
            self.advance_checked(completed)
            completed += 1
        return dict(status="verify_billing" if len(settled) < completed else "files_verified",
                    verified=completed, shots=len(self.videos), retriable=False,
                    estimated_committed=sum(summary["prices"][:completed]))

    def _completed_prefix(self) -> int:
        media, hashes = set(), set()
        for i, row in enumerate(self.data["shots"]):
            if not row.get("media"):
                require(not any(self.data["shots"][i+1:]), "Non-contiguous checkpoints.")
                return i
            require(row["media"] not in self.data["uploads"].values())
            require(row["media"] not in media and row["hash"] not in hashes, "Duplicate result.")
            require(Path(self.videos[i]["output"]).is_file(), "Restore the verified original before continuing.")
            shot = Shot(self.profile, self.task(i))
            require(shot.status(True)["phase"] == "verified")
            record = shot.store.load()
            require(record and record["steps"][0]["media_ids"] == [row["media"]])
            media.add(row["media"])
            hashes.add(row["hash"])
        return len(media)


def execute(profile: str, plan: Path, key: str, *, prepare: bool, approval: str | None, cap: int | None,
            tagged: bool = False, retry_files: bool = False, activity: Path | None = None) -> Row:
    try:
        require(not activity or approval is not None)
        require(not tagged or prepare, "Use --tag-prompts only with --prepare.")
        require(not retry_files or prepare or approval is not None, "Specify prepare or resume.")
        project, sources, videos = parse(plan)
        if not prepare and approval is None and cap is None:
            return dict(uploads=len(sources), durations=[v["duration"] for v in videos],
                        frames=[len(v["assets"]) for v in videos], submitted=False,
                        existing_outputs=sum(Path(v["output"]).exists() for v in videos))
        require(prepare == (approval is None and cap is None) and (prepare or (approval and cap is not None)))
        check_profile(profile, render=True)
        board = Board(profile, project, key, sources, videos)
        with exclusive(board.path):
            board.load()
            board.retry_files = retry_files
            return board.prepare(tagged) if prepare else board.run(str(approval), int(cap or 0), activity)
    except (OSError, TypeError, KeyError, ValueError, AttributeError) as exc:
        raise ValidationError("Cannot verify plan, checkpoint or local file. Inspect before continuing.") from exc


def adopt(board: Board, number: int, click: str, media: str, source: Path) -> Row:
    """Explicit human review only. Never issue a browser command or refund a reservation."""
    require(_valid_id(media) and _valid_id(click) and 1 <= number <= len(board.videos))
    i = number - 1
    require("cap" in board.data and media not in board.data["uploads"].values())
    require(all(r.get("media") for r in board.data["shots"][:i]))
    require(media not in [r.get("media") for r in board.data["shots"]])
    shot = Shot(board.profile, board.task(i))
    store = shot.store
    with exclusive(store.path), exclusive(store.path.parent / "web-profile"):
        shot.status(True)
        record = store.load()
        if not record or record.get("cancelled"):
            raise uncertain()
        row = record["steps"][0]
        require(row["click_id"] == click and row["phase"] in ("reconcile", "closed_by_operator", "awaiting_result"))
        require(row.get("candidate", media) == media, "Conflicting candidate. Stop and reconcile.")
        require(not row["media_ids"] or row["media_ids"] == [media], "Different receipt already recorded.")
        owner = _owner(store)
        require(owner == (None if row["phase"] == "closed_by_operator" else [store.identity, click]))
        _adopt_file(board, i, source, media)
        row.update(status="completed", phase="verified", media_ids=[media], reviewed=True)
        record["revision"] += 1
        store.save(record, resolution=True)
        _finish(store, record)
        board.data["shots"][i]["media"] = media
        board.save()
        return dict(shot=number, status="reviewed", submitted=False)


def _adopt_file(board: Board, i: int, source: Path, media: str) -> None:
    v, state = board.videos[i], board.data["shots"][i]
    target = Path(v["output"])
    require(source.suffix.lower() == ".mp4" and source.resolve() != target)
    checksum = file_hash(source)
    require(state.get("hash", checksum) == checksum and state.get("review_id", media) == media)
    require(checksum not in [r.get("hash") for r in board.data["shots"][:i]])
    _verify(source, v["duration"])
    state.update(hash=checksum, review_id=media, intent=True)
    board.save()
    if target.exists():
        require(file_hash(target) == checksum)
    else:
        publish(source, target, v["duration"], checksum)
