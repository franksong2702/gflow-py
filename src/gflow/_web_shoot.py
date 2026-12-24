"""One approved shot from quote to verified file. Reruns resume and never click twice."""
from __future__ import annotations

import json
from pathlib import Path
import re
import time

from . import _daily_budget
from . import _extension_host as bridge
from ._batch import BatchStore, Row, digest
from ._batch_lock import exclusive
from ._extension_generation import uncertain
from ._mcp_pause import check_profile
from ._storyboard import download_dir, file_hash, publish
from ._web_batch import _verify, reconcile_web
from .exceptions import GFlowError, ValidationError
from .paths import _atomic_write_json

POLL_SECONDS = 8
POLL_LIMIT = 90


def _cards(profile: str, project: str) -> list[Row]:
    return bridge.control(profile, project, "results")["results"]


def _downloaded(title: str, media: str | None, since: int) -> tuple[Path, str]:
    """The one new file Flow names after this card, as TITLE_xxxxxxxx.mp4."""
    prefix = re.escape(media[:8]) if media else "[0-9a-f]{8}"
    name = re.compile(re.escape(title.replace(" ", "_")) + f"_({prefix})" + r"(?: \(\d+\))?\.mp4", re.I)
    for _ in range(90):
        found = [(p, m[1].lower()) for p in download_dir().glob("*.mp4") if (m := name.fullmatch(p.name))
                 and not p.is_symlink() and p.is_file() and p.stat().st_ctime_ns >= since]
        if found:
            if len(found) > 1:
                raise ValidationError("Several new downloads match this card. Check them by hand.")
            return found[0]
        time.sleep(1)
    raise ValidationError("The download did not arrive. Check Chrome, then run the same command again.")


def fetch(profile: str, project: str, title: str, prompt: str, duration: int, output: Path) -> Row:
    """Open one titled card, require the exact prompt, then save its 720p original."""
    check_profile(profile)
    if output.suffix != ".mp4" or output.exists() or not output.parent.is_dir():
        raise ValidationError("Choose a new .mp4 path in an existing folder.")
    found = bridge.control(profile, project, "find", title=title, prompt=prompt)
    if found.get("state") != "found" or found["title"] != title:
        raise ValidationError("That card does not match the prompt.")
    since = time.time_ns()
    bridge.control(profile, project, "editor-download", title=title, editor=found["editor"])
    source, prefix = _downloaded(title, found.get("media"), since)
    checksum = file_hash(source)
    _verify(source, duration)
    publish(source, output, duration, checksum)
    return dict(media_id=found.get("media"), media_prefix=prefix, title=title, output=str(output), sha256=checksum)


class Shoot:
    def __init__(self, profile: str, project: str, key: str, task: Row, output: Path):
        self.profile, self.project, self.output = profile, project, output
        self.task = task
        self.store = BatchStore(profile, project, key, source="cli")
        self.key = key
        self.identity = digest(["shoot-v1", profile, project, key, task, str(output)])
        self.path = self.store.path.with_suffix(".shoot")
        self.data: Row = {}

    def save(self) -> None:
        _atomic_write_json(self.path, dict(self.data, identity=self.identity), durable=True)

    def load(self) -> None:
        if self.path.exists():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
            if self.data.pop("identity", None) != self.identity:
                raise ValidationError("This key belongs to a different shot. Use its original inputs.")

    def submit(self) -> None:
        if self.store.load():
            if "baseline" not in self.data:
                raise ValidationError("This key was submitted another way. Reconcile it instead.")
            return
        _daily_budget.check(self.task["credits"])
        cards = _cards(self.profile, self.project)
        if any(c["pending"] or not c["complete"] for c in cards):
            raise ValidationError("Another result is still pending in this project.")
        # No durable submission exists for this key, so the baseline can be renewed.
        self.data = dict(baseline=[c["title"] for c in cards])
        self.save()
        task = self.task
        quote = bridge.request(self.profile, self.project, task["assets"], task["duration"])
        if quote.get("estimated_credits") != task["credits"] or not quote.get("quote_id"):
            raise ValidationError(f"Price is {quote.get('estimated_credits')}, approved {task['credits']}. Not submitted.")
        bridge.generate(self.profile, self.project, key=self.key, quote_id=quote["quote_id"],
                        cap=task["credits"], confirm=True, **task)

    def wait(self) -> str:
        last = None
        for _ in range(POLL_LIMIT):
            time.sleep(POLL_SECONDS)
            fresh = [c for c in _cards(self.profile, self.project) if c["title"] not in self.data["baseline"]]
            if len(fresh) > 1 or any(c["failed"] for c in fresh):
                raise uncertain()
            title = None
            if fresh and not fresh[0]["pending"] and fresh[0]["complete"]:
                title = fresh[0]["title"]
            if title and title == last:
                return title
            last = title
        raise uncertain()

    def close(self) -> None:
        """The prompt and file were matched, so the attempt no longer blocks the next key."""
        row = self.store.status()
        step = row["steps"][0]
        if step["phase"] == "reconcile":
            reconcile_web(self.store, row["revision"], step["click_id"], confirm=True)

    def run(self) -> Row:
        with exclusive(self.path):
            try:
                return self._run()
            except GFlowError as exc:
                if self.store.path.exists():
                    # A later page or file check says nothing about the charge.
                    exc.charged, exc.next_action = "maybe", "reconcile"
                raise

    def _run(self) -> Row:
        self.load()
        if self.data.get("result"):
            if not self.output.is_file() or file_hash(self.output) != self.data["result"]["sha256"]:
                raise ValidationError("The saved clip changed or moved. Nothing was submitted.")
        else:
            if self.output.exists():
                raise ValidationError("Output exists. Choose a new path.")
            self.submit()
            if not self.data.get("title"):
                self.data["title"] = self.wait()
                self.save()
            self.data["result"] = fetch(self.profile, self.project, self.data["title"], self.task["prompt"],
                                        self.task["duration"], self.output)
            self.save()
        self.close()
        return dict(self.data["result"], estimated_credits=self.task["credits"], **_daily_budget.status())
