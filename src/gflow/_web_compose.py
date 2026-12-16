"""Offline portrait composer. No navigation, credentials, uploads or SDK fallback.

Control labels and the click receipt are a local fixture contract. In particular,
the receipt, asset IDs and artifact hash are not assumed to exist on a live site.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from playwright.async_api import Locator, Page

from ._web_controls import FlowControls
from ._batch import Row, digest
from ._web_batch import Artifact, Intent, Receipt
from .exceptions import ValidationError


class PortraitComposer:
    def __init__(self, tab: Page):
        self.tab = tab
        self.step: Row = {}
        self.used = False

    async def _check(self, project: str) -> None:
        if self.tab.url != "about:blank":
            raise ValidationError("Local composer only.")
        await FlowControls(self.tab, "about:blank").guard()
        heading = self.tab.get_by_role("heading")
        if await heading.get_attribute("data-project") != project:
            raise ValidationError("Wrong project.")

    def _button(self, name: str) -> Locator:
        return self.tab.get_by_role("button", name=name, exact=True)

    async def prepare(self, project: str, step: Row) -> Intent:
        await self._check(project)
        self.step = step
        self.controls = FlowControls(self.tab, "about:blank")
        await self.controls.configure(step.get("duration"))
        if "base_image" in step:
            raise ValidationError("Base image editing has no verified web control.")
        ids = [step[k] for k in ("start_frame", "end_frame") if k in step] + step.get("refs", [])
        for mid in ids:
            # Only this isolated fixture maps UUIDs to synthetic display names.
            await self.controls.pick(mid + ".png")
        self.prompt = self.tab.get_by_role("textbox", name="您希望创作什么？")
        await self.prompt.fill(step["prompt"])
        await self.prompt.blur()
        return await self._read(project)

    async def _read(self, project: str) -> Intent:
        await self._check(project)
        price = await self.controls.price()
        await self.controls.verify_inputs()
        if await self.prompt.input_value() != self.step["prompt"]:
            raise ValidationError("Prompt mismatch.")
        return Intent("", project, digest([dict(self.step, count=1), []]), price)

    async def click(self, expected: Intent) -> Receipt | None:
        if self.used or await self._read(expected.project) != Intent(
            "", expected.project, expected.fingerprint, expected.credits
        ):
            raise ValidationError("Cannot confirm submission.")
        self.used = True
        button = self._button("开始生成")
        # Synthetic event from this specific button, never a guess based on card order.
        await button.evaluate("""b => {
          b.acks = [];
          b.addEventListener('local-receipt', e => b.acks.push(e.detail));
        }""")
        await button.click()
        await self._check(expected.project)
        ids = await button.evaluate("b => b.acks")
        return Receipt(expected, ids[0]) if len(ids) == 1 else None

    async def _card(self, receipt: Receipt) -> Locator:
        await self._check(receipt.intent.project)
        card = self.tab.locator(f'article[data-result="{receipt.media_id}"]')
        if await card.count() != 1:
            raise ValidationError("Cannot identify result.")
        return card

    async def ready(self, receipt: Receipt) -> Artifact | Literal["pending"] | None:
        card = await self._card(receipt)
        if await card.get_by_role("progressbar").count():
            return "pending"
        sha = await card.get_attribute("data-sha256")
        return Artifact(receipt, sha) if sha else None

    async def download(self, receipt: Receipt, destination: Path) -> Receipt:
        card = await self._card(receipt)
        await card.get_by_role("button", name="下载").click()
        name = "720p 原始尺寸" if destination.suffix == ".mp4" else "原图 PNG"
        async with self.tab.expect_download(timeout=3000) as event:
            await card.get_by_role("link", name=name, exact=True).click()
        await (await event.value).save_as(destination)
        await self._check(receipt.intent.project)
        return receipt
