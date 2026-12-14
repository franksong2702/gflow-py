"""Planning MCP tools: check and price a multi-step plan before spending credits."""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from .._stats import report
from ..exceptions import ValidationError
from .._budget import resolve_max_credits
from ..capabilities import capabilities, capabilities_with_client
from ..preflight import GENERATION_OPS, preflight_steps, preflight_with_client
from ._batch import BatchStore
from ._errors import structured_tool
from ._toolctx import ToolContext


async def _plan(ctx: ToolContext, steps: list[dict[str, Any]], max_credits: int | None, offline: bool) -> dict[str, Any]:
    cap = resolve_max_credits(max_credits)
    if offline:
        return preflight_steps(steps, max_credits=cap, check_local_files=False, compare_models=True)
    with ctx.scheduler.mutation():
        client = await ctx.manager.get()
        return await preflight_with_client(
            client, steps, max_credits=cap, check_local_files=False, require_session=True, compare_models=True,
        )


def _check_focus(kind: str | None, step: dict[str, Any] | None, cap: int | None) -> None:
    if step is None:
        if cap is not None:
            raise ValidationError("A credit cap requires a concrete step.")
        return
    family = GENERATION_OPS.get(str(step.get("op", "")).strip().lower().replace("-", "_"))
    if not family or (kind and kind != family):
        raise ValidationError("Provide a generation step matching kind.")


def register(ctx: ToolContext) -> None:
    """Register this group's tools on ``ctx.mcp`` (called from ``create_server``)."""
    mcp = ctx.mcp
    manager = ctx.manager

    @mcp.tool()
    @structured_tool
    async def flow_stats(period: Literal["day", "week"] = "day", offset: int = 0, diagnostic: bool = False) -> dict[str, Any]:
        """Local profile report. Offset 0 is this day or Monday-based week, 1 is previous (max 11).
        Set diagnostic=True for redacted recent writes and period upload_attempts.
        Upload attempts do not establish success. Null means unknown.
        No network. Balance movement is not a per-job charge. Check status before interpreting totals.
        """
        if not 0 <= offset <= 11:
            raise ValidationError("Stats offset must be between 0 and 11.")
        return await asyncio.to_thread(report, ctx.resolved_profile, period, offset, diagnostic=diagnostic)

    @mcp.tool()
    @structured_tool
    async def flow_scheduler_status() -> dict[str, Any]:
        """Inspect local generation capacity, cooldown and pending job IDs without contacting Flow."""
        return {**ctx.scheduler.status(), "session_renewal": manager.renewal_telemetry()}

    @mcp.tool()
    @structured_tool
    async def flow_capabilities(
        kind: Literal["image", "video"] | None = None,
        offline: bool = True,
        step: dict[str, Any] | None = None,
        max_credits: int | None = None,
    ) -> dict[str, Any]:
        """Discover generation modes before planning. Defaults to offline, without a Flow session.

        Supply a single manifest step to get a focused model comparison instead of the full
        matrix. Pass max_credits with step to compare against a cap. Ask whether an
        image is a start_frame or an ingredient (refs) before planning. Keep duration explicit when switching aliases. Online comparisons read the
        catalog and credits once each. Only enabled, priced choices can produce a quote_id.
        For Lite, client_seconds lists encodable durations in focused options.
        For images, native_resolution_selector=false means only the service default is available.
        Compare documented and implemented seconds for each alias. With offline=false, read
        the model catalog once. An enabled family is not proof of access. live_verified=null
        means no render was tested. Use flow_preflight for exact parameters and pricing.
        """
        _check_focus(kind, step, max_credits)
        if step is not None:
            return await _plan(ctx, [step], max_credits, offline)
        if offline:
            return capabilities(kind)
        with ctx.scheduler.mutation():
            return await capabilities_with_client(await manager.get(), kind)

    @mcp.tool()
    @structured_tool
    async def flow_preflight(
        steps: list[dict[str, Any]],
        max_credits: int | None = None,
        offline: bool = False,
    ) -> dict[str, Any]:
        """Check and price a plan of Flow operations **without uploading, submitting or spending credits**.

        `steps` uses the `gflow batch` manifest step schema, e.g.
        `{"op": "generate_video", "step_id": "shot1", "model": "omni", "duration": 5,
        "start_frame": "$kf1", "end_frame": "$kf2", "prompt": "..."}`. Supported ops: create_project, edit, edit_video, extend, extend_video, frame_save, generate_image, generate_video, upload, upload_image, upload_video.
        Video generation defaults to Omni 4s, matching flow_generate_video. Extensions default to Omni 8s.
        Omni 11–15s requires a verified paid plan. Offline plans flag requires_paid_plan.
        Later steps may reference earlier outputs as `$step_id` or `$prev`.

        options compares aliases at the same duration and input shape. compatible covers model
        constraints only. quotable requires enabled access, a known tier and a price. Check the
        top-level ok and budget as well. No automatic fallback.
        options[].price_rank compares exact tier prices for this step (1 is cheapest).
        Check plan_budget_status for the cost of replacing just this step. Re-run
        preflight with the chosen model and explicit duration. No automatic switching.
        Pass the selected step's quote_id as expected_quote to the matching direct MCP generation,
        or extension call. Edits have no verified quote. Keep the original max_credits. A missing quote_id means
        no confirmable price or access. Run preflight again after changing any option.

        Returns per step: `ok`, resolved `mode` and `model_key`, `estimated_credits` with its
        `cost_basis` (`catalog`, `no_generation`, `price_unknown`, `unknown`), and actionable
        `errors` / `warnings`. Totals: `total_known_credits`, `unknown_cost_steps`, and
        `budget.status` (`not_set`, `within_budget`, `over_budget`, `unverifiable` when a budget
        is set but some price is unknown). `ok` is false if any step or the budget fails.

        A loaded catalog with catalog_status=not_listed or disabled fails that step
        even without a budget. Check flow_capabilities before changing models.
        An unknown flag or offline plan cannot establish access.

        Uses Flow's read-only model catalog for exact model keys and prices unless
        `offline=true`. `max_credits` defaults to `GFLOW_MAX_CREDITS`. Local file paths are not
        checked here: the server may not share your filesystem. If live planning reports a stop,
        honor it. Offline validation remains available and never clears a pause.
        """
        return await _plan(ctx, steps, max_credits, offline)

    @mcp.tool()
    @structured_tool
    async def flow_batch_status(project_id: str, batch_key: str) -> dict[str, Any]:
        """Read the local checkpoint only. Never poll Flow, submit work or spend credits."""
        return BatchStore(ctx.resolved_profile, project_id, batch_key).status()
