"""Offline portrait composer. No navigation, credentials, uploads or SDK fallback.

Control labels and the click receipt are a local fixture contract. In particular,
the receipt, asset IDs and artifact hash are not assumed to exist on a live site.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from playwright.async_api import Locator, Page

from ._batch import Row, digest
from ._web_batch import Artifact, Intent, Receipt
from .exceptions import RiskChallengedError, ValidationError


class PortraitComposer:
    def __init__(self, tab: Page):
        self.tab = tab
        self.step: Row = {}
        self.used = False

    async def _check(self, project: str) -> None:
        if self.tab.url != "about:blank":
            raise ValidationError("Local composer only.")
        if await self.tab.get_by_role("alert").count():
            raise RiskChallengedError("Composer stopped.")
        heading = self.tab.get_by_role("heading")
        if await heading.get_attribute("data-project") != project:
            raise ValidationError("Wrong project.")

    def _button(self, name: str) -> Locator:
        return self.tab.get_by_role("button", name=name, exact=True)

    def _radio(self, name: str) -> Locator:
        return self.tab.get_by_role("radio", name=name, exact=True)

    def _slots(self) -> list[tuple[str, str]]:
        step = self.step
        if step["op"] == "generate_video":
            slots = [("第一帧", step["start_frame"])]
            if "end_frame" in step:
                slots.append(("最后一帧", step["end_frame"]))
            return slots
        refs = [(f"参考图{i}", mid) for i, mid in enumerate(step.get("refs", []), 1)]
        if "base_image" in step:
            refs.insert(0, ("底图", step["base_image"]))
        return refs

    async def _pick(self, project: str, slot: str, mid: str) -> None:
        await self._check(project)
        await self._button(slot).click()
        picker = self.tab.get_by_role("dialog", name="已有素材")
        # IDs have been validated by plan_steps. Never infer a match from filenames.
        option = picker.locator(f'button[data-media="{mid}"]')
        if await option.count() != 1 or not await option.is_visible():
            raise ValidationError("Missing or ambiguous project asset.")
        await option.click()
        await picker.wait_for(state="hidden")

    async def prepare(self, project: str, step: Row) -> Intent:
        await self._check(project)
        self.step = step
        video = step["op"] == "generate_video"
        await self.tab.get_by_role("checkbox", name="Flow 智能体").uncheck()
        await self._button("生成设置").click()
        self.settings = ["视频", "帧", "9:16", "x1", "720p"] if video else ["图片", "9:16", "x1"]
        for name in self.settings:
            await self._radio(name).check()
        self.model = self.tab.get_by_role("combobox", name="模型系列")
        self.label = "Omni 1.2 Flash" if video else "Nano Banana 3"
        if await self.model.input_value() != step["model"]:
            await self.model.select_option(label=self.label)
        if video:
            slider = self.tab.get_by_role("slider", name="时长")
            delta = step["duration"] - int(await slider.input_value())
            if abs(delta) > 15:
                raise ValidationError("Unknown duration control.")
            for _ in range(abs(delta)):
                await slider.press("ArrowRight" if delta > 0 else "ArrowLeft")
        for slot, mid in self._slots():
            await self._pick(project, slot, mid)
        prompt = self.tab.get_by_role("textbox", name="提示词")
        await prompt.fill(step["prompt"])
        await prompt.blur()
        return await self._read(project)

    async def _read(self, project: str) -> Intent:
        await self._check(project)
        t, step = self.tab, self.step
        if await t.get_by_role("checkbox", name="Flow 智能体").is_checked():
            raise ValidationError("Direct generation not selected.")
        for name in self.settings:
            if not await self._radio(name).is_checked():
                raise ValidationError("Incorrect generation setting.")
        if (await self.model.input_value() != step["model"]
                or await self.model.locator("option:checked").inner_text() != self.label):
            raise ValidationError("Wrong model.")
        if "duration" in step:
            if await t.get_by_role("slider", name="时长").input_value() != str(step["duration"]):
                raise ValidationError("Wrong duration.")
        await self._check_inputs()
        price = re.fullmatch(r"([0-9]+) 个点数", await t.get_by_role("note").inner_text())
        if not price:
            raise ValidationError("Unknown price.")
        return Intent("", project, digest([dict(step, count=1), []]), int(price[1]))

    async def _check_inputs(self) -> None:
        t, step = self.tab, self.step
        if await t.locator("[data-selected]").count() != len(self._slots()):
            raise ValidationError("Unexpected input count.")
        for slot, mid in self._slots():
            if await self._button(slot).get_attribute("data-selected") != mid:
                raise ValidationError("Wrong input.")
        if await t.get_by_role("textbox", name="提示词").input_value() != step["prompt"]:
            raise ValidationError("Prompt mismatch.")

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
