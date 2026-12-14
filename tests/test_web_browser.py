"""Opt-in, local HTML only. No live navigation or persistent browser state."""

import base64
import os
import hashlib
from pathlib import Path
import subprocess

import pytest

from gflow._batch import BatchStore, digest
from gflow._batch_engine import run
from gflow._batch_lock import exclusive
from gflow._web_batch import Artifact, Intent, Receipt, WebDriver
from gflow.exceptions import RiskChallengedError, ValidationError
from test_web_batch import STEP, MID, OTHER, START, END

pytestmark = pytest.mark.skipif(
    os.getenv("GFLOW_TEST_LOCAL_BROWSER") != "1",
    reason="Requires installed Chrome and a desktop session",
)


class LocalPage:
    def __init__(self, tab):
        self.tab = tab
        self.clicks = 0
        tab.on("console", self.log)

    def log(self, msg):
        if msg.text == "clicked":
            self.clicks += 1

    async def check(self):
        assert self.tab.url == "about:blank"
        if await self.tab.get_by_role("alert").is_visible():
            raise RiskChallengedError("stop")

    async def prepare(self, project, step):
        await self.check()
        t = self.tab
        assert project == "project" and step == STEP
        await t.get_by_role("checkbox").uncheck()
        self.controls = [
            t.get_by_role("radio", name=name, exact=True)
            for name in ("视频", "帧", "9:16", "720p", "x1")
        ]
        for control in self.controls:
            await control.check()
        self.bindings = [
            (t.get_by_role("combobox", name=k), v)
            for k, v in [
                ("模型系列", "Omni 1.2 Flash"),
                ("第一帧", "A.png"),
                ("最后一帧", "B.png"),
            ]
        ]
        for control, value in self.bindings:
            if (await control.locator("option").all_text_contents()).count(value) != 1:
                raise ValidationError("Ambiguous input")
            await control.select_option(label=value)
        await t.get_by_role("slider").press("End")
        await t.get_by_role("textbox").fill(step["prompt"])
        await t.get_by_role("textbox").blur()
        return await self.readback()

    async def readback(self):
        await self.check()
        t = self.tab
        if not all([await control.is_checked() for control in self.controls]):
            raise ValidationError("Changed selection")
        model, first, last = [
            await control.input_value() for control, _ in self.bindings
        ]
        actual = dict(
            op="generate_video",
            step_id=STEP["step_id"],
            model=model,
            start_frame=first,
            end_frame=last,
            aspect_ratio="9:16",
            resolution="720p",
            count=1,
            duration=int(await t.get_by_role("slider").input_value()),
            prompt=await t.get_by_role("textbox").input_value(),
        )
        price = await t.get_by_role("note").inner_text()
        if not price.endswith(" 个点数") or not price[:-4].isdecimal():
            raise ValidationError("Unknown price")
        project = await t.get_by_role("heading").get_attribute("data-project")
        return Intent("", project, digest([actual, []]), int(price[:-4]))

    async def click(self, expected):
        snapshot = await self.readback()
        assert snapshot == Intent(
            "", expected.project, expected.fingerprint, expected.credits
        )
        # Test-only click receipt. No receipt -> never inspect the list for a substitute.
        button = self.tab.get_by_role("button", name="开始生成")
        await button.evaluate(
            """(el,attempt) => {
          el.dataset.attempt = attempt;
          el.replies = [];
          el.addEventListener('mock-receipt', e => el.replies.push(e.detail));
        }""",
            expected.attempt,
        )
        await button.click()
        await self.check()
        ids = await button.evaluate("el => el.replies")
        if len(ids) != 1:
            return None
        ack = ids[0]
        observed = Intent(
            ack["attempt"], ack["project"], snapshot.fingerprint, snapshot.credits
        )
        return Receipt(observed, ack["id"])

    async def link(self, receipt):
        await self.check()
        card = self.tab.locator(f'article[data-media="{receipt.media_id}"]')
        if await self.tab.get_by_role("heading").count() != 1:
            return None
        if (
            await self.tab.get_by_role("heading").get_attribute("data-project")
            != receipt.intent.project
        ):
            return None
        if await card.count() != 1:
            return None
        link = card.get_by_role("link", name="下载 720p 原始尺寸")
        await link.wait_for(timeout=2000)
        return link

    async def ready(self, receipt):
        if await self.tab.get_by_text("Refreshed", exact=True).count():
            return "pending"
        link = await self.link(receipt)
        if not link:
            return None
        # The synthetic original is embedded in its link, before any download.
        data = (await link.get_attribute("href")).split(",", 1)[1]
        return Artifact(receipt, hashlib.sha256(base64.b64decode(data)).hexdigest())

    async def download(self, receipt, destination):
        link = await self.link(receipt)
        assert link
        async with self.tab.expect_download(timeout=3000) as event:
            await link.click()
        await (await event.value).save_as(destination)
        return receipt


def make_clip(clip, color):
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            f"color={color}:s=720x1280:r=24",
            "-t",
            "10",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            str(clip),
        ],
        check=True,
    )


@pytest.mark.asyncio
async def test_isolated_chrome(tmp_path, monkeypatch):
    from playwright.async_api import async_playwright

    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.delenv("GFLOW_MAX_CREDITS", raising=False)
    clip = tmp_path / "demo.mp4"
    other = tmp_path / "other.mp4"
    make_clip(clip, "blue")
    make_clip(other, "red")
    template = (Path(__file__).parent / "fixtures/web/compose.html").read_text()
    template = (
        template.replace("@MID@", MID)
        .replace("@START@", START)
        .replace("@END@", END)
        .replace("@OTHER@", OTHER)
        .replace("@OTHER_VIDEO@", base64.b64encode(other.read_bytes()).decode())
        .replace("@VIDEO@", base64.b64encode(clip.read_bytes()).decode())
    )
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel="chrome", headless=False)
        try:
            ctx = await browser.new_context(offline=True, service_workers="block")
            blocked = []

            async def deny(route):
                blocked.append(True)
                await route.abort()

            await ctx.route("**/*", deny)
            for case in (
                "swap",
                "project",
                "stale",
                "foreign_download",
                "foreign",
                "normal",
                "two",
                "lost",
                "duplicate_result",
                "duplicate_ack",
                "refresh",
                "duplicate",
                "reset",
                "price",
                "unknown",
                "risk_before",
                "risk_after",
            ):
                tab = await ctx.new_page()
                await tab.set_content(template.replace("@CASE@", case))
                page = LocalPage(tab)
                store = BatchStore(case, "project", "episode")

                async def advance(resume=False):
                    with exclusive(store.path):
                        return await run(
                            WebDriver(page, 30),
                            store,
                            "project",
                            [STEP],
                            resume,
                            None,
                            30,
                        )

                try:
                    if case in (
                        "duplicate",
                        "reset",
                        "price",
                        "unknown",
                        "swap",
                        "project",
                    ):
                        with pytest.raises(ValidationError):
                            await advance()
                        assert page.clicks == 0
                    elif case.startswith("risk"):
                        with pytest.raises(RiskChallengedError):
                            await advance()
                        assert page.clicks == int(case == "risk_after")
                    else:
                        state = await advance()
                        if case == "foreign":
                            await tab.locator("article[data-media]").wait_for(
                                timeout=1500
                            )
                        if case == "refresh":
                            await tab.set_content("<p>Refreshed</p>")
                            assert (await advance(True))["steps"][0][
                                "phase"
                            ] == "awaiting_result"
                            await tab.set_content(template.replace("@CASE@", case))
                            await tab.evaluate("id=>appendResult(id)", MID)
                        for _ in range(2):
                            state = await advance(True)
                        target = store.path.with_suffix(".mp4")
                        if case in ("normal", "two", "refresh"):
                            assert state["status"] == "completed" and state["steps"][0][
                                "media_ids"
                            ] == [MID]
                            assert target.read_bytes() == clip.read_bytes()
                        else:
                            assert state["status"] == "uncertain"
                            assert not target.exists()
                        assert (
                            page.clicks == 1
                            and state["budget"]["estimated_committed"] == 30
                        )
                    print("checked", case, page.clicks)
                finally:
                    await tab.close()
            assert not blocked
        finally:
            await browser.close()
