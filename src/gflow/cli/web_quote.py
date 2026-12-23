"""Explicit, non-submitting price inspection for the portrait workflow."""
from __future__ import annotations

import os
from typing import TYPE_CHECKING

import click

from .._extension_host import request
from .._lease import ProfileLease
from .._interstitial import BrowserWatch
from .._mcp_pause import check_profile, risk_scope
from .._web_batch import _valid_id
from .._web_controls import FlowControls
from ..exceptions import GFlowError, ValidationError
from ..paths import STORAGE_ENV, get_profile_dir
from ._common import CliState, _emit_json, _run, cli

if TYPE_CHECKING:
    from playwright.async_api import Page


async def inspect_quote(tab: Page, url: str, assets: tuple[str, ...], duration: int | None,
                        profile: str | None = None) -> dict:
    controls = FlowControls(tab, url, (lambda: check_profile(profile)) if profile else None)
    await controls.configure(duration)
    for name in assets:
        await controls.pick(name)
    price = await controls.price()
    await controls.clear_quote()
    return dict(source="flow_web", submitted=False, model=controls.model,
                aspect_ratio="9:16", count=1, duration=duration, resolution="720p" if duration else "2K",
                thinking=None if duration else "medium", input_count=len(assets),
                asset_identity="thumbnail_only", estimated_credits=price)


async def _quote(state: CliState, project: str, assets: tuple[str, ...], duration: int | None,
                 extension: bool = False) -> dict:
    state.check_write(render=False)
    if extension:
        if state.storage or os.environ.get(STORAGE_ENV) or state.headed is False:
            raise ValidationError("The extension uses the connected Chrome project only.")
        assert state.profile
        return request(state.profile, project, list(assets), duration)
    if state.storage or os.environ.get(STORAGE_ENV) or state.headed is False or state.browser_engine == "patchright":
        raise ValidationError("Requires the profile's normal headed Chrome session.")
    if not _valid_id(project) or len(assets) not in (1, 2) or any(not name.strip() for name in assets):
        raise ValidationError("Provide a project UUID and one or two exact existing image names.")
    if duration is not None and not 3 <= duration <= (10 if len(assets) == 2 else 15):
        raise ValidationError("Invalid frame duration.")
    assert state.profile
    profile = state.profile
    folder = get_profile_dir(profile, create=False) / "browser_profile"
    if not folder.is_dir():
        raise ValidationError("Missing existing browser profile.")
    from playwright.async_api import async_playwright

    url = f"https://flow.google.com/project/{project}"
    try:
        async with ProfileLease(folder, purpose="web-quote"), async_playwright() as pw:
            with risk_scope(profile):
                ctx = await pw.chromium.launch_persistent_context(
                    str(folder), channel="chrome", headless=False, locale="zh-CN", accept_downloads=False
                )
                watch = BrowserWatch(ctx, profile)
                with watch.guard():  # also covers closing, which can deliver a last event or time out
                    try:
                        check_profile(profile)
                        tab = await ctx.new_page()
                        tab.set_default_timeout(4500)
                        await watch.goto(tab, url, wait_until="domcontentloaded", timeout=30000)
                        await tab.get_by_role("button", name="设置触发器", exact=True).wait_for(timeout=15000)
                        return await inspect_quote(tab, url, assets, duration, profile)
                    finally:
                        await ctx.close()
    except GFlowError:
        raise
    except Exception:
        raise ValidationError("Could not verify the Chinese Flow page. No generation requested.") from None


@cli.command("web-quote")
@click.argument("project")
@click.option("--asset", "assets", multiple=True, required=True, help="Exact existing image name, in frame order.")
@click.option("--duration", type=int, help="Omni clip seconds. Omit for a Nano Banana 3 still.")
@click.option("--extension", is_flag=True, help="Use a connected Chrome extension. No browser launch or fallback.")
@click.pass_obj
def web_quote(state: CliState, project: str, assets: tuple[str, ...], duration: int | None,
              extension: bool) -> None:
    """Experimental: read the signed-in Chinese Flow composer's price without generating."""
    result = _run(_quote(state, project, assets, duration, extension))
    if state.as_json:
        _emit_json(result)
    else:
        click.echo(f"Flow web · {result['model']} · {result['estimated_credits']} credits (not submitted)")
        if result.get("quote_id"):
            click.echo(f"Quote ID {result['quote_id']} (single use, valid for {result['valid_for_seconds']}s)")
        elif extension:
            click.echo("Price only. No usable gallery IDs for generation.")
