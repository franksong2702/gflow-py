"""One approved shot from quote to saved file. Reruns resume and never click twice.

Flow exposes no ID that ties a finished card or a download to one click. The saved
clip is therefore a candidate. The project guard stays until its pictures are reviewed.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable
import json
from pathlib import Path
import re
import time
from typing import Any

from . import _daily_budget, _pacing
from . import _extension_host as bridge
from ._batch import BatchStore, Row, digest
from ._batch_lock import BUSY, exclusive
from ._extension_generation import uncertain
from ._mcp_pause import check_profile
from ._storyboard import download_dir, file_hash, publish
from ._web_batch import _guard, _verify, reconcile_web
from .exceptions import GFlowError, ValidationError
from .paths import _atomic_write_json

POLL_SECONDS = 8
POLL_LIMIT = 90
SETTLE_SECONDS = 5
BUSY_MESSAGE = "Another local gflow command is working on this shot. Wait for it to finish."


def _cards(profile: str, project: str) -> list[Row]:
    return bridge.control(profile, project, "results")["results"]


def _sort_cards(cards: list[Row], baseline: list[Any]) -> tuple[list[Row], bool]:
    """Cards added since the baseline, and whether the newest one repeats a title without proof.

    A repeated title counts as new only if the project gained a card of that title and
    this one shows a media ID that no baseline card had. The ID can load late, so a
    baseline card of that title without one leaves the question open.
    """
    # Shots saved by older versions list titles only.
    known = [(b, None) if isinstance(b, str) else (b[0], b[1]) for b in baseline]
    before = Counter(title for title, _ in known)
    now = Counter(c["title"] for c in cards)
    ids = {media for _, media in known}
    unproven = {title for title, media in known if media is None}

    def added(card: Row) -> bool:
        title, media = card["title"], card["media"]
        if title not in before:
            return True
        return now[title] > before[title] and title not in unproven and media is not None and media not in ids
    new = [c for c in cards if added(c)]
    top = cards[0]["title"] if cards else None
    return new, not new and 0 < before[top] < now[top]


def _candidates(title: str, media: str | None) -> list[tuple[Path, str]]:
    """Flow names an original TITLE_xxxxxxxx.mp4, ending in the clip's own prefix."""
    prefix = re.escape(media[:8]) if media else "[0-9a-f]{8}"
    name = re.compile(re.escape(title.replace(" ", "_")) + f"_({prefix})" + r"(?: \(\d+\))?\.mp4", re.I)
    return [(p, m[1].lower()) for p in download_dir().glob("*.mp4")
            if (m := name.fullmatch(p.name)) and not p.is_symlink() and p.is_file()]


def _downloaded(title: str, media: str | None, before: set[Path], dispatched: int | None) -> tuple[Path, str]:
    # A clip submitted at `dispatched` cannot share a prefix with an older file.
    # File times can lag the clock by a few milliseconds, so allow a second.
    old = {prefix for p, prefix in _candidates(title, None)
           if dispatched and p.stat().st_ctime_ns < dispatched - 10**9}
    for _ in range(90):
        if any(p not in before for p, _ in _candidates(title, media)):
            # Another download of the same title could land first. Let both show up.
            time.sleep(SETTLE_SECONDS)
            found = [(p, prefix) for p, prefix in _candidates(title, media) if p not in before]
            if len(found) != 1 or found[0][1] in old:
                raise ValidationError("New downloads do not identify this clip. Check them by hand.")
            return found[0]
        time.sleep(1)
    raise ValidationError("The download did not arrive. Check Chrome, then run the same command again.")


def fetch(profile: str, project: str, title: str, prompt: str, duration: int, output: Path,
          *, card: str | None = None, dispatched: int | None = None, checkpoint: Callable[[Row], None] = lambda result: None) -> Row:
    """Open one titled card, require the exact prompt, then save its 720p original.

    ``card`` is its media ID in the result list, for titles that appear more than once.
    """
    check_profile(profile)
    if output.suffix != ".mp4" or output.exists() or not output.parent.is_dir():
        raise ValidationError("Choose a new .mp4 path in an existing folder.")
    pick: Row = {"card": card} if card else {}
    found = bridge.control(profile, project, "find", title=title, prompt=prompt, **pick)
    if found.get("state") != "found" or found["title"] != title:
        raise ValidationError("That card does not match the prompt.")
    before = {p for p, _ in _candidates(title, None)}
    bridge.control(profile, project, "editor-download", title=title, editor=found["editor"], **pick)
    source, prefix = _downloaded(title, found.get("media"), before, dispatched)
    checksum = file_hash(source)
    _verify(source, duration)
    result = dict(media_id=found.get("media"), media_prefix=prefix, title=title, output=str(output), sha256=checksum)
    checkpoint(result)
    publish(source, output, duration, checksum)
    return result


class Shoot:
    def __init__(self, profile: str, project: str, key: str, task: Row, output: Path):
        self.profile, self.project, self.output = profile, project, output
        self.task = task
        self.store = BatchStore(profile, project, key, source="cli")
        self.key = key
        self.identity = digest(["shoot-v1", profile, project, key, task, str(output)])
        self.path = self.store.path.with_suffix(".shoot")
        self.data: Row = {}
        self.unclear = False

    @classmethod
    def saved_as(cls, profile: str, project: str, key: str) -> Shoot:
        """Reopen a key from its own checkpoint."""
        path = BatchStore(profile, project, key, source="cli").path.with_suffix(".shoot")
        if not path.is_file():
            raise ValidationError("No saved shot for this key.")
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(profile, project, key, data["task"], Path(data["output"]))

    def save(self) -> None:
        _atomic_write_json(self.path, dict(self.data, identity=self.identity, task=self.task, output=str(self.output)), durable=True)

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
        self.data = dict(baseline=[[c["title"], c["media"]] for c in cards], dispatched=time.time_ns())
        self.save()
        task = self.task
        quote = bridge.request(self.profile, self.project, task["assets"], task["duration"])
        if quote.get("estimated_credits") != task["credits"] or not quote.get("quote_id"):
            raise ValidationError(f"Price is {quote.get('estimated_credits')}, approved {task['credits']}. Not submitted.")
        _pacing.wait_for_slot(lambda: check_profile(self.profile, render=True), take=False)
        bridge.generate(self.profile, self.project, key=self.key, quote_id=quote["quote_id"],
                        cap=task["credits"], confirm=True, **task)

    def require_click(self) -> None:
        """Without a reported click a matching card can belong to somebody else."""
        step = self.store.status()["steps"][0]
        if step.get("stopped_before_click") or step.get("click_reported") is not True:
            raise GFlowError("This shot has no confirmed click, so no clip is claimed for it. "
                             "Check Flow and reconcile the key by hand.",
                             retriable=False, charged="maybe", next_action="reconcile", details={"resume": False})

    def fresh(self) -> Row | None:
        """Flow lists the newest card first. Anything else changing is ambiguous."""
        cards = _cards(self.profile, self.project)
        new, self.unclear = _sort_cards(cards, self.data["baseline"])
        if len(new) > 1 or any(c["failed"] for c in new) or (new and cards[0] is not new[0]):
            raise uncertain()
        return new[0] if new and new[0]["complete"] and not any(c["pending"] for c in cards) else None

    def wait(self) -> Row:
        last, unclear = None, 0
        for _ in range(POLL_LIMIT):
            time.sleep(POLL_SECONDS)
            card = self.fresh()
            if card and card == last:
                return card
            last = card
            # One odd list can be a page still loading. Two in a row will not improve.
            unclear = unclear + 1 if self.unclear else 0
            if unclear > 1:
                raise GFlowError(
                    "The newest card has the title of an older one and nothing tells them apart. "
                    "No clip was claimed. Save it by hand in Flow, then reconcile this key.",
                    retriable=False, charged="maybe", next_action="reconcile", details={"resume": False})
        raise uncertain()

    def accept(self, sha256: str) -> Row:
        """Record that the saved clip was watched and belongs to this shot. No refund, no submission."""
        with exclusive(self.path, message=BUSY_MESSAGE):
            self.load()
            if not self.data.get("done") or not self.saved() or sha256 != self.data["result"]["sha256"]:
                raise ValidationError("Accept only the saved clip of this key, by its exact SHA-256.")
            self.require_click()
            row = self.store.status()
            step = row["steps"][0]
            guard = _guard(self.store)
            ours = guard and guard[0] == [self.store.identity, step["click_id"]]
            # An interrupted close leaves the guard behind an already closed record.
            if step["phase"] == "reconcile" or (step["phase"] == "closed_by_operator" and ours):
                closed = reconcile_web(self.store, row["revision"], step["click_id"], confirm=True)
                if closed.get("guard_warning"):
                    raise GFlowError("The review is recorded but the next shot is still locked. "
                                     "Check GFLOW_HOME permissions, then run web accept again.",
                                     retriable=False, charged="no", next_action="none")
            return dict(accepted=True, sha256=sha256, submitted=False)

    def run(self) -> Row:
        with exclusive(self.path, message=BUSY_MESSAGE):
            try:
                return self._run()
            except GFlowError as exc:
                if self.store.path.exists():
                    # A later page or file check says nothing about the charge.
                    exc.charged = "maybe"
                    # A busy local lock says nothing about the shot either. Rerunning resumes it.
                    if exc.details.get("cause") != BUSY:
                        exc.next_action = "reconcile"
                raise

    def saved(self) -> bool:
        """True once the clip named by the last checkpoint is in place."""
        result = self.data.get("result")
        if not self.output.exists() and not self.output.is_symlink():
            if self.data.get("done"):
                raise ValidationError("The saved clip was moved. Nothing was submitted.")
            return False
        if not result or not self.output.is_file() or file_hash(self.output) != result["sha256"]:
            raise ValidationError("A different file is at the output path. Nothing was submitted.")
        return True

    def _run(self) -> Row:
        self.load()
        if not self.saved():
            self.submit()
            self.require_click()
            if not self.data.get("title"):
                card = self.wait()
                repeated = card["title"] in {b if isinstance(b, str) else b[0] for b in self.data["baseline"]}
                self.data.update(title=card["title"], card=card["media"] if repeated else None)
                self.save()
            fetch(self.profile, self.project, self.data["title"], self.task["prompt"], self.task["duration"],
                  self.output, card=self.data.get("card"), dispatched=self.data["dispatched"], checkpoint=self._checkpoint)
        self.data["done"] = True
        self.save()
        return dict(self.data["result"], status="review", next="Watch the clip, then run gflow web accept.", estimated_credits=self.task["credits"], **_daily_budget.status())

    def _checkpoint(self, result: Row) -> None:
        self.data["result"] = result
        self.save()
