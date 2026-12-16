"""Isolated extension execution driver. No registration, navigation or SDK path."""
from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from playwright.async_api import JSHandle, Locator, Page

from ._batch import BatchStore, Row, digest
from ._mcp_pause import check_profile
from ._web_batch import EXECUTOR, Intent, Receipt, _inputs, _guard, _valid_id, journal_receipt
from ._web_compose import PortraitComposer
from .exceptions import GFlowError, RiskChallengedError, ValidationError


def _script() -> str:
    package = Path(__file__).resolve().parent
    root = package / "_extension_files"
    if not root.is_dir():
        root = package.parents[1] / "extension"
    body = "\n".join((root / name).read_text(encoding="utf-8").replace("export ", "", 1)
                     for name in ("quote.js", "offline.js"))
    return "job => {\n" + body + """
      if (location.href!=='about:blank') throw Error('Local fixture required');
      return quote(job, offlineDraft({...job, permit:window[job.binding]}));
    }"""


def _verify(reply: Row) -> None:
    if reply.get("error") == "risk":
        raise RiskChallengedError("Web execution paused.")
    if reply.get("error"):
        raise ValidationError("Unverified extension draft or receipt.")


class ExtensionPage(PortraitComposer):
    """One draft per instance. Playwright only hosts an offline Chrome document."""

    def __init__(self, tab: Page, store: BatchStore):
        super().__init__(tab)
        self.store = store
        self.draft: JSHandle | None = None
        self.intent: Intent | None = None
        self.inputs: list[str] = []
        self.block: GFlowError | None = None

    def _permit(self) -> bool:
        try:
            check_profile(self.store.profile, render=True)
        except GFlowError as exc:
            self.block = exc
            return False
        return True

    def _response(self, result: Row) -> None:
        if self.block:
            raise self.block
        _verify(result)

    async def discard(self) -> None:
        draft, self.draft = self.draft, None
        if draft:
            self.used = True
            try:
                if self.intent:
                    self._response(await draft.evaluate("d => d.discard()"))
            finally:
                await draft.dispose()

    async def _check(self, project: str) -> None:
        if project != self.store.project_id:
            raise ValidationError("Different project.")
        check_profile(self.store.profile, render=True)
        await super()._check(project)

    async def prepare(self, project: str, step: Row) -> Intent:
        await self._check(project)
        ids = _inputs(step)
        if (self.used or self.draft is not None or "base_image" in step or len(ids) not in (1, 2)
                or len(set(ids)) != len(ids) or not all(map(_valid_id, ids))):
            raise ValidationError("Expected unique existing project inputs.")
        # The offline gallery uses deterministic names, never inferred on live pages.
        binding = "permit_" + uuid4().hex
        await self.tab.expose_function(binding, self._permit)
        job = dict(project=project, kind="image", assets=[i + ".png" for i in ids],
                   ids=ids, prompt=step["prompt"], binding=binding)
        if step["op"] == "generate_video":
            job.update(kind="video", duration=step["duration"])
        self.draft = await self.tab.evaluate_handle(_script(), job)
        result = await self.draft.evaluate("d => ({error:d.error, credits:d.credits})")
        self._response(result)
        self.inputs = ids
        self.intent = Intent("", project, digest([dict(step, count=1), []]), result["credits"])
        return self.intent

    def _reserved(self, intent: Intent) -> bool:
        record = self.store.load()
        if not record or record.get("executor") != EXECUTOR:
            return False
        row = record["steps"][0]
        return (
            row.get("click_id") == intent.attempt and row.get("fingerprint") == intent.fingerprint
            and row.get("quoted_credits") == intent.credits and row["status"] == "uncertain"
            and _guard(self.store) == ([self.store.identity, intent.attempt], None)
        )

    async def click(self, expected: Intent) -> Receipt | None:
        draft, self.draft = self.draft, None
        if not draft or self.used:
            raise ValidationError("No unused extension draft.")
        self.used = True
        try:
            await self._check(expected.project)
            if (self.intent != Intent("", expected.project, expected.fingerprint, expected.credits)
                    or not self._reserved(expected)):
                raise ValidationError("Unreserved draft.")
            reply = await draft.evaluate("d => d.submit()")
            self._response(reply)
            if reply["id"] in self.inputs:
                raise ValidationError("Input cannot be a result.")
            receipt = Receipt(expected, reply["id"])
            journal_receipt(self.store, receipt)
            return receipt
        finally:
            await draft.dispose()

    async def _card(self, receipt: Receipt) -> Locator:
        if not _valid_id(receipt.media_id):
            raise ValidationError("Invalid output ID.")
        record = self.store.load()
        if not record:
            raise ValidationError("Missing checkpoint.")
        row = record["steps"][0]
        if (row.get("click_id") != receipt.intent.attempt or row["media_ids"] != [receipt.media_id]
                or row["fingerprint"] != receipt.intent.fingerprint):
            raise ValidationError("Different output.")
        card = await super()._card(receipt)
        kind = "video" if row["op"] == "generate_video" else "image"
        if not await card.is_visible() or await card.get_attribute("data-kind") != kind:
            raise ValidationError("Unverified result type.")
        return card

    async def download(self, receipt: Receipt, destination: Path) -> Receipt:
        card = await self._card(receipt)
        await card.get_by_role("button", name="下载", exact=True).click()
        card = await self._card(receipt)
        video = destination.suffix == ".mp4"
        name = "720p 原始尺寸" if video else "原图 PNG"
        mimes = ["video/mp4"] if video else ["image/png", "image/jpeg"]
        link = card.get_by_role("link", name=name, exact=True)
        async with self.tab.expect_download(timeout=3000) as event:
            await link.evaluate("""(a, mimes) => {
              if (location.href !== "about:blank" || !a.hasAttribute("download") ||
                  !mimes.some(m=>a.href.startsWith("data:"+m+";base64,"))) throw Error("Local original required");
              a.click();
            }""", mimes)
        await (await event.value).save_as(destination)
        await self._card(receipt)
        return receipt
