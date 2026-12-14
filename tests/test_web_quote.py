"""Price inspection never submits or starts an SDK session."""
import json
import os
from pathlib import Path

import pytest
from click.testing import CliRunner

from gflow._mcp_pause import PauseStore
from gflow._web_controls import FlowControls
from gflow.cli.main import cli
from gflow.cli.web_quote import inspect_quote
from gflow.exceptions import RiskChallengedError, ValidationError

PROJECT = "10000000-0000-4000-8000-000000000001"


def test_paused_quote_never_opens_browser(tmp_path, monkeypatch):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    PauseStore("test").record("risk")
    result = CliRunner().invoke(cli, ["-p", "test", "--json", "web-quote", PROJECT, "--asset", "a.png"])
    assert result.exit_code != 0
    assert json.loads(result.output)["error_code"] == "RISK_CHALLENGED"
    assert PauseStore("test").active() == "risk"


@pytest.mark.parametrize("args", [["--duration", "0"], ["--duration", "12", "--asset", "b.png"]])
def test_invalid_duration_before_launch(tmp_path, monkeypatch, args):
    monkeypatch.setenv("GFLOW_HOME", str(tmp_path))
    result = CliRunner().invoke(cli, ["--json", "web-quote", PROJECT, "--asset", "a.png", *args])
    assert result.exit_code != 0
    assert "Invalid frame duration" in result.output


@pytest.mark.skipif(os.getenv("GFLOW_TEST_LOCAL_BROWSER") != "1", reason="Requires desktop Chrome")
@pytest.mark.asyncio
async def test_page_only_pricing():
    from playwright.async_api import async_playwright

    html = (Path(__file__).parent / "fixtures/web/portrait.html").read_text()
    url = "about:blank"
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel="chrome", headless=False)
        try:
            ctx = await browser.new_context(offline=True, service_workers="block")
            tab = await ctx.new_page()
            tab.set_default_timeout(1800)

            async def reset():
                await tab.set_content(html)
                await tab.evaluate("assets(['a','b'])")
                return FlowControls(tab, url)

            for duration, cost in [(None, 0), (10, 30), (12, 42), (13, 48)]:
                await reset()
                names = ("a.png",) if duration in (12, 13) else ("a.png", "b.png")
                quote = await inspect_quote(tab, url, names, duration)
                assert quote["estimated_credits"] == cost
                assert quote["asset_identity"] == "thumbnail_only"
                assert not quote["submitted"] and not await tab.evaluate("requests")
                assert not await tab.locator("textarea").input_value()
                assert not await tab.get_by_role("img", name="素材图片").count()
            controls = await reset()
            await controls.configure(10)
            await controls.pick("a.png")
            await tab.locator("textarea").fill("draft")
            with pytest.raises(ValidationError, match="draft"):
                await controls.clear_quote()
            assert await tab.locator("textarea").input_value() == "draft"
            controls = await reset()
            await tab.evaluate("assets(['a'])")
            with pytest.raises(ValidationError, match="ambiguous"):
                await controls.source("a.png")
            await tab.evaluate("""() => document.body.insertAdjacentHTML('beforeend',
                '<div role=alert hidden>RISK_CHALLENGED</div><div role=alert>连接中断</div>')""")
            with pytest.raises(ValidationError, match="alert"):
                await controls.guard()
            await tab.evaluate("document.querySelector('[role=alert]').hidden=false")
            with pytest.raises(RiskChallengedError):
                await controls.guard()
            controls = await reset()
            await controls.configure(13)
            await controls.pick("a.png")
            await tab.evaluate("""() => setTimeout(()=> document.querySelector('#price').textContent='52 个点数', 750)""")
            with pytest.raises(ValidationError, match="changing"):
                await controls.price()
            assert not await tab.evaluate("requests")
            await tab.evaluate("document.querySelector('#time span').remove()")
            with pytest.raises(ValidationError, match="duration"):
                await controls.seconds()
        finally:
            await browser.close()
