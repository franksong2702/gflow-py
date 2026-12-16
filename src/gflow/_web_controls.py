"""Chinese Flow controls shared by headed price inspection and local execution."""
from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING
from collections.abc import Callable
from urllib.parse import urlsplit

from .exceptions import RiskChallengedError, ValidationError

if TYPE_CHECKING:
    from playwright.async_api import Locator, Page


class FlowControls:
    def __init__(self, tab: Page, project_url: str, check: Callable[[], None] | None = None):
        self.check = check
        self.tab = tab
        self.url = project_url
        self.sources: list[str] = []

    def button(self, name: str) -> Locator:
        return self.tab.get_by_role("button", name=name, exact=True)

    def radio(self, name: str) -> Locator:
        return self.tab.get_by_role("radio", name=name, exact=True)

    async def guard(self) -> None:
        if self.check is not None:
            self.check()
        actual, wanted = urlsplit(self.tab.url), urlsplit(self.url)
        if actual[:3] != wanted[:3]:
            raise ValidationError("Wrong project or expired sign-in.")
        alerts = self.tab.get_by_role("alert")
        messages = [await alert.inner_text() for alert in await alerts.all() if await alert.is_visible()]
        if any(re.search(r"RISK_CHALLENGED|unusual activity|检测到异常活动", text, re.I) for text in messages):
            raise RiskChallengedError("Flow reported unusual activity.")
        if messages:
            raise ValidationError("Review the visible Flow alert before continuing.")

    async def direct(self) -> None:
        await self.guard()
        if not await self.button("Flow 智能体").get_by_text("spark_off", exact=True).is_visible():
            raise ValidationError("Select direct generation with Flow Agent off.")

    async def toggle(self) -> None:
        await self.guard()
        await self.button("设置触发器").click()

    async def seconds(self) -> int:
        # aria-valuetext is an index. Only the visible label represents seconds.
        slider = self.tab.get_by_role("slider", name="时长", exact=True)
        label = await slider.evaluate(r"""slider => {
          for(let el=slider.parentElement; el && el!==document.body; el=el.parentElement){
            const text=el.innerText.trim();
            if(!text) continue;
            const match=/^(?:时长\s*)?([0-9]+)\s*秒$/.exec(text);
            if(match) return match[1];
            if(text!=="时长") break;
          }
          return null;
        }""")
        if not label:
            raise ValidationError("Cannot read the duration next to the slider.")
        return int(label)

    async def set_seconds(self, target: int) -> None:
        slider = self.tab.get_by_role("slider", name="时长", exact=True)
        current = await self.seconds()
        if not 3 <= current <= 15:
            raise ValidationError("Unexpected duration.")
        for _ in range(abs(target - current)):
            await self.guard()
            await slider.press("ArrowRight" if target > current else "ArrowLeft")
        if await self.seconds() != target:
            raise ValidationError("Requested duration not selectable.")

    async def empty_prompt(self) -> bool:
        prompt = self.tab.get_by_role("textbox", name="您希望创作什么？", exact=True)
        return await prompt.evaluate("e => (e.value ?? e.innerText).trim().length === 0")

    async def clear_quote(self) -> None:
        # Only clear the same selections we added to a previously empty composer.
        await self.direct()
        await self.verify_inputs()
        if not await self.empty_prompt():
            raise ValidationError("Composer changed. Leaving the draft intact.")
        clear = self.button("清除提示")
        await clear.click()
        await clear.wait_for(state="hidden")
        if await self.tab.get_by_role("img", name="素材图片").count():
            raise ValidationError("Could not clear the temporary image selection.")

    async def configure(self, duration: int | None) -> None:
        await self.direct()
        if (await self.tab.get_by_role("img", name="素材图片").count() or await self.button("清除提示").count()
                or not await self.empty_prompt()):
            raise ValidationError("Start with an empty composer.")
        await self.toggle()
        self.settings = ["视频", "帧", "720p", "9:16", "x1"] if duration else ["图片", "2K", "中", "x1"]
        self.duration = duration
        self.model = "Omni 1.2 Flash" if duration else "Nano Banana 3"
        for name in self.settings:
            await self.guard()
            control = self.radio(name)
            if not await control.is_checked():
                await control.click()
        if duration:
            await self.set_seconds(duration)
        await self.verify_settings()
        await self.toggle()

    async def verify_settings(self) -> None:
        await self.direct()
        label = await self.button("选择模型系列").inner_text()
        if label.replace("arrow_drop_down", "").strip().removeprefix("🍌").strip() != self.model:
            raise ValidationError("Select the requested model family in Flow first.")
        for name in self.settings:
            if not await self.radio(name).is_checked():
                raise ValidationError("Flow settings mismatch.")
        if self.duration:
            if await self.seconds() != self.duration:
                raise ValidationError("Flow duration mismatch.")
        elif not await self.button("宽高比：9:16").is_visible():
            raise ValidationError("Select portrait image framing in Flow first.")

    async def source(self, name: str) -> str:
        tile = self.tab.get_by_role("group", name=name, exact=True)
        if await tile.count() != 1:
            raise ValidationError("Missing or ambiguous project tile.")
        tiles = self.tab.get_by_role("img", name="显示用户图片的图块", exact=True)
        src = await tile.get_by_role("img", name="显示用户图片的图块", exact=True).get_attribute("src")
        urls = await tiles.evaluate_all("els => els.map(e => e.getAttribute('src'))")
        if not src or urls.count(src) != 1 or src in self.sources:
            raise ValidationError("Cannot distinguish project thumbnails.")
        return src

    async def verify_inputs(self) -> None:
        images = self.tab.get_by_role("img", name="素材图片", exact=True)
        actual = await images.evaluate_all("els => els.map(e => e.getAttribute('src'))")
        if actual != self.sources:
            raise ValidationError("Selected assets or their order changed.")
        if self.duration and len(actual) == 1 and not await self.button("结束").is_visible():
            raise ValidationError("Start frame required.")

    async def pick(self, name: str) -> None:
        await self.direct()
        src = await self.source(name)
        slot = ("结束" if self.sources else "开始") if self.duration else "在提示框中添加素材"
        await self.button(slot).click()
        picker = self.tab.get_by_role("listbox", name="资源列表")
        option = picker.get_by_role("option", name=name if self.duration else name + " 图片", exact=True)
        await picker.wait_for()
        if await option.count() != 1:
            raise ValidationError("Missing or ambiguous image option.")
        await self.guard()
        await option.click()
        if await picker.is_visible():
            preview = self.tab.get_by_role("img", name=f"“{name}”的预览", exact=True)
            await preview.wait_for()
            await self.guard()
            await self.button("添加到提示").click()
        await picker.wait_for(state="hidden")
        await self.guard()
        self.sources.append(src)
        await self.tab.get_by_role("img", name="素材图片", exact=True).nth(len(self.sources)-1).wait_for()
        await self.verify_inputs()

    async def read_price(self) -> int:
        await self.verify_settings()
        await self.verify_inputs()
        link = self.tab.get_by_role("link", name=re.compile(r"^[0-9]+\s*个点数$"))
        if await link.count() != 1:
            raise ValidationError("Missing or ambiguous credit quote.")
        line = await link.evaluate("e => e.parentElement.innerText")
        match = re.fullmatch(r"\s*生成将消耗\s*([0-9]+)\s*个点数\s*", line)
        if not match:
            raise ValidationError("Cannot identify total credits.")
        return int(match[1])

    async def price(self) -> int:
        await self.toggle()
        first = await self.read_price()
        for _ in range(3):
            await asyncio.sleep(0.5)
            if await self.read_price() != first:
                raise ValidationError("The displayed credit quote is still changing.")
        await self.verify_settings()
        await self.verify_inputs()
        await self.toggle()
        await self.direct()
        return first
