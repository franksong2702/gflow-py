"""Local desktop Chrome only. Synthetic page, existing assets and media files."""
import base64
import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from gflow._batch import BatchStore
from gflow._batch_engine import run
from gflow._batch_lock import exclusive
from gflow._web_batch import WebDriver
from gflow._web_compose import PortraitComposer
from gflow._mcp_pause import PauseStore
from gflow.exceptions import RiskChallengedError, ValidationError
from test_web_batch import START, END, MID, OTHER, STEP


async def advance(tab, store, step, price, resume=False):
    with exclusive(store.path):
        return await run(WebDriver(PortraitComposer(tab), price), store, "project",
                         [step], resume, None, price)


def output(path, seconds, mid):
    args = ["-t", str(seconds), "-c:v", "libx264", "-preset", "ultrafast"] if seconds else ["-frames:v", "1"]
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i",
                    "color=blue:s=720x1280:r=24", *args, str(path)], check=True)
    data = path.read_bytes()
    mime = "video/mp4" if seconds else "image/png"
    return dict(id=mid, video=bool(seconds), sha=hashlib.sha256(data).hexdigest(),
                url=f"data:{mime};base64," + base64.b64encode(data).decode())


@pytest.mark.skipif(os.getenv("GFLOW_TEST_LOCAL_BROWSER") != "1", reason="Requires desktop Chrome")
@pytest.mark.asyncio
async def test_portrait_session(tmp_path, monkeypatch):
    from playwright.async_api import async_playwright

    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    monkeypatch.delenv("GFLOW_MAX_CREDITS", raising=False)
    html = (Path(__file__).parent / "fixtures/web/portrait.html").read_text()
    blocked = []

    async def deny(route):
        blocked.append(True)
        await route.abort()

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel="chrome", headless=False)
        try:
            ctx = await browser.new_context(offline=True, service_workers="block")
            await ctx.route("**/*", deny)
            tab = await ctx.new_page()
            tab.set_default_timeout(2000)
            key = dict(op="generate_image", step_id="key", model="3", aspect_ratio="9:16",
                       refs=[START, END], prompt="本地测试\n竖屏关键帧")
            saved = None
            for seconds in (0, 12, 13, 3, 5, 6, 10):
                store = BatchStore("test", "project", f"shot{seconds}")
                step = dict(STEP, duration=seconds) if seconds else key
                slots = [["第一帧", START], ["最后一帧", END]]
                if seconds in (12, 13):
                    assert saved
                    del step["end_frame"]
                    step["start_frame"] = saved
                    slots = [["第一帧", saved]]
                if not seconds:
                    slots = [["参考图1", START], ["参考图2", END]]
                suffix = ".mp4" if seconds else ".png"
                src = tmp_path / f"demo{seconds}{suffix}"
                artifact = output(src, seconds, OTHER if seconds else MID)
                await tab.set_content(html)
                await tab.evaluate("args => { assets(args[0]); window.output=args[1] }",
                                   [[END, START, MID] if seconds else [END, START], artifact])
                price = {0: 0, 3: 9, 5: 15, 6: 18, 10: 30, 12: 42, 13: 48}[seconds]
                state = await advance(tab, store, step, price)
                assert state["status"] == "running"
                assert state["budget"]["estimated_committed"] == price
                if not seconds:
                    saved = state["steps"][0]["media_ids"][0]
                    assert saved == MID
                assert (await advance(tab, store, step, price, True))["status"] == "running"
                await tab.evaluate("finish()")
                assert await tab.evaluate("requests") == [
                    ["视频" if seconds else "图片", step["model"], "9:16", "x1", *slots, step["prompt"]]
                ]
                if seconds == 10:
                    # Reopen the project in a new isolated tab with just the saved result card.
                    markup = await tab.get_by_role("article").last.evaluate("el => el.outerHTML")
                    await tab.close()
                    tab = await ctx.new_page()
                    tab.set_default_timeout(2000)
                    await tab.set_content('<h1 data-project="project">离线项目</h1>' + markup)
                    await tab.evaluate("""() => {
                      document.querySelector('button').onclick=()=>document.querySelector('a').hidden=false;
                    }""")
                await advance(tab, store, step, price, True)
                assert (await advance(tab, store, step, price, True))["status"] == "completed"
                assert store.path.with_suffix(suffix).read_bytes() == src.read_bytes()
            await tab.set_content(html)
            await tab.evaluate("id => assets([id])", START)
            store = BatchStore("test", "project", "missing")
            with pytest.raises(ValidationError):
                await advance(tab, store, STEP, 30)
            assert not await tab.evaluate("requests")
            await tab.set_content(html)
            await tab.evaluate("ids => assets(ids)", [START, END])
            with pytest.raises(ValidationError):
                await advance(tab, store, STEP, 18)
            assert not await tab.evaluate("requests")
            # Restore the approved plan, then lose the click receipt. The visible
            # completed card alone cannot prove ownership, even on a fresh adapter.
            await tab.set_content(html)
            await tab.evaluate("args => { assets(args[0]); window.output=args[1] }",
                               [[START, END], dict(artifact, lost=True)])
            assert (await advance(tab, store, STEP, 30))["status"] == "uncertain"
            await tab.evaluate("finish()")
            assert (await advance(tab, store, STEP, 30, True))["status"] == "uncertain"
            assert len(await tab.evaluate("requests")) == 1
            assert not store.path.with_suffix(".mp4").exists()
            # Separate isolated profile. A visible stop after clicking must pause it.
            stop = BatchStore("stop", "project", "risk")
            await tab.set_content(html)
            await tab.evaluate("""args => {
                assets(args[0]); window.output=args[1];
                document.querySelector('#send').addEventListener('click', () => {
                    document.body.insertAdjacentHTML('beforeend', '<p role="alert">RISK_CHALLENGED</p>');
                });
            }""", [[START, END], artifact])
            with pytest.raises(RiskChallengedError):
                await advance(tab, stop, STEP, 30)
            assert PauseStore("stop").active() == "risk"
            assert stop.status()["status"] == "uncertain"
            assert len(await tab.evaluate("requests")) == 1
            assert not blocked
        finally:
            await browser.close()
