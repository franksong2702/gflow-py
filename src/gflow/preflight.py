"""Plan a batch of Flow operations without touching Flow.

``preflight_steps`` checks every step of a ``gflow batch`` manifest (the same schema the
MCP ``flow_preflight`` tool accepts) with the exact validators the SDK runs before
submitting (``gflow._validate``). It never uploads, opens a browser, submits work or
spends credits. The caller may pass Flow's model catalog (a read-only lookup) to resolve
prices; without it, costs are reported as unknown instead of guessed.

The report lists, per step: whether it would be accepted, the resolved mode and model
key, the credit estimate and its basis, and actionable errors / warnings. Totals and an
optional budget check (``max_credits``) cover the whole plan.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import _model_policy as defaults
from ._budget import duration_priced, estimate_credits_from_catalog
from ._validate import (
    EXTENSION_REQUIREMENT, extension_eligibility,
    RetiredImageModel, check_count, check_edit_request, check_image_options,
    check_image_request, check_long_omni, check_video_inputs, check_video_request, omni_paid,
)
from .exceptions import GFlowError, ValidationError, VideoShapeError
from .exceptions import AuthError, QuotaExceededError, RateLimitedError, RiskChallengedError
from .capabilities import ALIASES, DOCUMENTATION, catalog_status, lite_duration_conflict
from ._creation_options import compare, describe
from ._creation_quote import quote_id
from .types import ModelVariant

GENERATION_OPS = {
    "generate_image": "image",
    "generate_video": "video",
    "extend": "video",
    "extend_video": "video",
    "edit": "video",
    "edit_video": "video",
}
NON_GENERATION_OPS = {"create_project", "upload", "upload_image", "upload_video", "frame_save"}
SUPPORTED_OPS = sorted(set(GENERATION_OPS) | NON_GENERATION_OPS)

# Step fields that may hold `$step_id` / `${step_id}` / `$prev` references.
_REF_FIELDS = ("refs", "references", "start_frame", "end_frame", "base_image", "video_media_id", "video", "scene_id")
# Ops whose output can be referenced by later steps.
_PRODUCING_OPS = set(GENERATION_OPS) | {"create_project", "upload", "upload_image", "upload_video", "frame_save"}


@dataclass
class StepReport:
    index: int
    op: str | None
    step_id: str | None
    ok: bool = True
    mode: str | None = None
    model_key: str | None = None
    catalog_status: str = "unknown"
    count: int = 1
    estimated_credits: int | None = None
    cost_basis: str = "unknown"  # "catalog" | "no_generation" | "price_unknown" | "unknown"
    errors: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    requires_paid_plan: bool = False
    extension_eligibility: str | None = None
    duration_seconds: int | None = None
    quote_id: str | None = None
    options: list[dict[str, Any]] = field(default_factory=list)

    def fail(self, message: str, *, field_name: str | None = None) -> None:
        self.ok = False
        err: dict[str, Any] = {"code": "INVALID_INPUT", "message": message}
        if field_name:
            err["field"] = field_name
        self.errors.append(err)


def _video_duration(step: Mapping[str, Any]) -> int:
    """Use the same omitted-duration policy as direct calls."""
    op = str(step.get("op")).strip().lower().replace("-", "_")
    default = (defaults.EXTENSION_SECONDS if op in {"extend", "extend_video"}
               else defaults.generation_seconds(str(step.get("model") or defaults.VIDEO)))
    seconds = _parse_seconds(step.get("duration", step.get("duration_seconds", default)))
    if "duration" in step and "duration_seconds" in step and seconds != _parse_seconds(step["duration_seconds"]):
        raise VideoShapeError("Conflicting duration and duration_seconds. Supply one duration in seconds.")
    return seconds


def _parse_seconds(value: Any) -> int:
    if isinstance(value, str) and value.strip().isdecimal():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise VideoShapeError("Video duration must be a positive integer in seconds.")
    return value


def _generation_count(step: Mapping[str, Any]) -> int:
    raw = step.get("count", 1)
    if isinstance(raw, str) and raw.strip().isdecimal():
        raw = int(raw)
    return check_count(raw, what="Batch generation")


def _refs_in(value: Any) -> list[str]:
    if isinstance(value, list):
        return [v for v in value if isinstance(v, str) and v.startswith("$")]
    return [value] if isinstance(value, str) and value.startswith("$") else []


def _ref_token(ref: str) -> str:
    return ref[2:-1].strip() if (ref.startswith("${") and ref.endswith("}")) else ref[1:].strip()


def _check_refs(rep: StepReport, step: Mapping[str, Any], known: set[str], has_prev: bool) -> None:
    for fname in _REF_FIELDS:
        for ref in _refs_in(step.get(fname)):
            token = _ref_token(ref)
            if token == "prev":
                if not has_prev:
                    rep.fail(f"{fname}: '$prev' is used before any earlier step produces an ID.", field_name=fname)
            elif token not in known:
                names = ", ".join(sorted(known)) or "none"
                rep.fail(
                    f"{fname}: {ref!r} does not match an earlier step_id (defined so far: {names}).",
                    field_name=fname,
                )


def _check_local_paths(rep: StepReport, step: Mapping[str, Any], base_dir: Path) -> None:
    op = rep.op or ""
    if op in ("upload", "upload_image", "upload_video"):
        raw = step.get("paths") if "paths" in step else (step.get("path") or step.get("file_path"))
        if "paths" in step and (not isinstance(raw, list) or not raw):
            rep.fail("'paths' must be a non-empty list.", field_name="paths")
            return
        if not raw:
            rep.fail("missing 'path' (or 'paths').", field_name="path")
            return
        for p in raw if isinstance(raw, list) else [raw]:
            full = Path(str(p)).expanduser()
            full = full if full.is_absolute() else base_dir / full
            if not full.is_file():
                rep.fail(f"local file not found: {p}", field_name="path")


def _check_catalog(rep: StepReport, models: Sequence[ModelVariant] | None) -> Sequence[ModelVariant] | None:
    if models is None or rep.model_key is None:
        return models
    kind = GENERATION_OPS[rep.op or ""]
    matches = [m for m in models if m.kind == kind and m.key == rep.model_key]
    rep.catalog_status = catalog_status({m.enabled for m in matches})
    if rep.catalog_status in ("not_listed", "disabled"):
        reason = "does not list" if not matches else "disables"
        rep.fail(
            f"Flow's catalog {reason} {kind} model {rep.model_key!r}. "
            "Check account capabilities for this mode and duration before submitting.",
            field_name="model",
        )
    elif any(lite_duration_conflict(m) for m in matches):
        rep.catalog_status = "unknown"
        rep.fail("Catalog duration conflicts with the 8s Lite request.", field_name="duration")
    elif rep.catalog_status == "unknown":
        rep.warnings.append("The model is listed but its enabled status is unclear. Verify access before submitting.")
    return matches


def _price(
    rep: StepReport,
    models: Sequence[ModelVariant] | None,
    service_tier: int | None,
) -> None:
    if rep.model_key is None:
        return
    if models is None:
        rep.cost_basis = "unknown"
        rep.warnings.append("Credit cost unknown: the model catalog was not loaded (offline preflight).")
        return
    if rep.mode == "IMAGE":
        dates = {m.retirement_date for m in models if m.kind == "image" and m.key == rep.model_key and m.retirement_date}
        for date in sorted(dates):
            rep.warnings.append(f"Flow catalog lists retirement on {date} for {rep.model_key}. Verify availability.")
    if duration_priced(rep.model_key, rep.mode):
        rep.cost_basis = "price_unknown"
        rep.warnings.append("Cannot verify the billing unit and effective video span from the catalog.")
        return
    estimate = estimate_credits_from_catalog(models, rep.model_key, service_tier=service_tier, count=rep.count)
    if estimate is None:
        rep.cost_basis = "price_unknown"
        rep.warnings.append(f"Credit cost unknown: Flow's catalog has no price for {rep.model_key!r}.")
    else:
        rep.estimated_credits = estimate
        rep.cost_basis = "catalog"


def _validate_generation(
    rep: StepReport,
    step: Mapping[str, Any],
    valid_keys: Mapping[str, Collection[str] | None],
    service_tier: int | None,
) -> None:
    op = rep.op
    refs = step.get("refs", step.get("references")) or []
    n_refs = len(refs) if isinstance(refs, list) else 1
    if not str(step.get("prompt") or "").strip() and op not in ("edit", "edit_video"):
        rep.warnings.append("prompt is empty.")
    if op == "generate_image":
        check_image_options(step)
        rep.count = _generation_count(step)
        rep.model_key = check_image_request(
            str(step.get("model") or defaults.IMAGE),
            aspect_ratio=str(step.get("aspect") or step.get("aspect_ratio") or "16:9"),
            count=rep.count,
            n_references=n_refs,
            valid_keys=valid_keys.get("image"),
        )
        rep.mode = "IMAGE"
        if rep.model_key == "GEM_PIX_2":
            rep.warnings.append(
                f"Google lists Nano Banana Pro as Ultra-only with retirement on {defaults.NB_PRO_RETIREMENT}. "
                "Verify availability before using it."
            )
    elif op == "generate_video":
        check_video_inputs(step)
        rep.count = _generation_count(step)
        plan = check_video_request(
            str(step.get("model") or defaults.VIDEO),
            aspect_ratio=str(step.get("aspect") or step.get("aspect_ratio") or "16:9"),
            resolution=str(step.get("resolution") or "720p"),
            duration_seconds=_video_duration(step),
            count=rep.count,
            start=bool(step.get("start_frame")),
            end=bool(step.get("end_frame")),
            n_references=n_refs,
            valid_keys=valid_keys.get("video"),
        )
        rep.mode, rep.model_key = plan.mode, plan.model_key
        rep.requires_paid_plan = plan.requires_paid
    elif op in ("extend", "extend_video"):
        if not step.get("video_media_id"):
            rep.fail("missing 'video_media_id'.", field_name="video_media_id")
            return
        plan = check_video_request(
            str(step.get("model") or defaults.VIDEO),
            mode="EXTEND_VIDEO",
            aspect_ratio=str(step.get("aspect") or step.get("aspect_ratio") or "16:9"),
            resolution=str(step.get("resolution") or "720p"),
            duration_seconds=_video_duration(step),
            n_references=n_refs,
            valid_keys=valid_keys.get("video"),
        )
        rep.mode, rep.model_key = plan.mode, plan.model_key
        rep.requires_paid_plan = plan.requires_paid
    else:  # edit / edit_video
        if not (step.get("video") or step.get("video_media_id")):
            rep.fail("missing 'video' or 'video_media_id'.", field_name="video")
            return
        rep.count = _generation_count(step)
        rep.model_key = check_edit_request(
            str(step.get("model") or defaults.VIDEO_EDIT),
            prompt=str(step.get("prompt") or ""),
            resolution=str(step.get("resolution") or "720p"),
            aspect_ratio=step.get("aspect") or step.get("aspect_ratio"),
            count=rep.count,
            n_references=n_refs,
            service_tier=service_tier,
            start_time_seconds=step.get("start_time_seconds"),
            end_time_seconds=step.get("end_time_seconds"),
            valid_keys=valid_keys.get("video"),
        )
        rep.mode = "EDIT_VIDEO"
        end = step.get("end_time_seconds")
        rep.requires_paid_plan = end is not None and float(end) - float(step.get("start_time_seconds") or 0) > 10


def _check_step(
    index: int,
    step: Any,
    *,
    seen_ids: set[str],
    has_prev: bool,
    valid_keys: Mapping[str, Collection[str] | None],
    service_tier: int | None,
    base_dir: Path | None,
) -> StepReport:
    if not isinstance(step, dict) or not isinstance(step.get("op"), str):
        rep = StepReport(index=index, op=None, step_id=None)
        rep.fail("each step must be an object with a string 'op'.", field_name="op")
        return rep
    op = step["op"].strip().lower().replace("-", "_")  # same normalization as `gflow batch`
    step_id = str(step["step_id"]).strip() if step.get("step_id") else None
    rep = StepReport(index=index, op=op, step_id=step_id)
    if op not in SUPPORTED_OPS:
        rep.fail(f"unsupported op {op!r}. Supported: {', '.join(SUPPORTED_OPS)}.", field_name="op")
        return rep
    if step_id is not None and step_id in seen_ids:
        rep.fail(f"duplicate step_id {step_id!r}.", field_name="step_id")
    _check_refs(rep, step, seen_ids, has_prev)
    if base_dir is not None:
        _check_local_paths(rep, step, base_dir)
    if op == "frame_save" and not step.get("video_media_id"):
        rep.fail("missing 'video_media_id'.", field_name="video_media_id")
    if op in NON_GENERATION_OPS:
        rep.catalog_status = "not_applicable"
        rep.estimated_credits, rep.cost_basis = 0, "no_generation"
        return rep
    try:
        _validate_generation(rep, step, valid_keys, service_tier)
    except VideoShapeError as exc:
        rep.fail(str(exc), field_name="model")
        rep.errors[-1]["reason"] = "video_shape"
    except RetiredImageModel as exc:
        rep.fail(str(exc), field_name="model")
        rep.errors[-1]["reason"] = "retired"
    except GFlowError as exc:
        rep.fail(str(exc))
    return rep


def _tier_price(matches: Sequence[ModelVariant] | None, tier: int | None) -> bool:
    if not matches or tier is None:
        return False
    prices = {m.credits_by_tier.get(tier) for m in matches}
    return None not in prices and len(prices) == 1


def _assess_extension(rep: StepReport, paid: bool, conditional: bool) -> None:
    if rep.mode == "EXTEND_VIDEO" and rep.requires_paid_plan:
        rep.extension_eligibility = extension_eligibility(paid, rep.catalog_status)
        if conditional:
            rep.warnings.append(EXTENSION_REQUIREMENT)
        elif rep.ok and rep.extension_eligibility != "confirmed":
            rep.fail(EXTENSION_REQUIREMENT, field_name="model")


def _assess(rep: StepReport, step: Mapping[str, Any], models: Sequence[ModelVariant] | None,
            tier: int | None, paid: bool, conditional: bool) -> None:
    if not rep.ok or not rep.model_key or not rep.mode:
        return
    if rep.mode not in ("IMAGE", "EDIT_VIDEO"):
        rep.duration_seconds = _video_duration(step)
    if rep.requires_paid_plan and rep.mode != "EXTEND_VIDEO":
        if conditional and "edit_entry" not in rep.model_key:
            rep.warnings.append("Omni 11–15s requires a paid plan. Verify account access before submitting.")
        else:
            try:
                check_long_omni(paid, rep.model_key)
            except ValidationError as exc:
                rep.fail(str(exc), field_name="end_time_seconds" if rep.mode == "EDIT_VIDEO" else "duration")
                return
    matches = _check_catalog(rep, models)
    _assess_extension(rep, paid, conditional)
    if not rep.ok:
        return
    _price(rep, matches, tier)
    if rep.catalog_status == "enabled" and rep.estimated_credits is not None:
        if not _tier_price(matches, tier):
            rep.warnings.append("Estimate uses a fallback or conflicting price. Verify the account tier price.")
            return
        rep.quote_id = quote_id(step, mode=rep.mode, key=rep.model_key, count=rep.count,
                                cost=rep.estimated_credits, seconds=rep.duration_seconds)


def _options(rep: StepReport, step: Mapping[str, Any], keys: Mapping[str, Collection[str] | None],
             models: Sequence[ModelVariant] | None, tier: int | None, paid: bool,
             conditional: bool) -> list[dict[str, Any]]:
    """Compare model substitutions only. Preserve the original effective duration."""
    if any(e.get("field") in (*_REF_FIELDS, "step_id") for e in rep.errors):
        return []  # A different alias cannot repair a missing dependency.
    fixed = dict(step)
    if rep.op in ("generate_video", "extend", "extend_video"):
        try:
            fixed["duration"] = _video_duration(step)
        except ValidationError:
            return []
    options = []
    for alias in ALIASES[GENERATION_OPS[rep.op or ""]]:
        candidate = dict(fixed, model=alias)
        row = StepReport(rep.index, rep.op, None)
        try:
            _validate_generation(row, candidate, keys, None if paid else tier)
            _assess(row, candidate, models, tier, paid, conditional)
        except GFlowError as exc:
            row.fail(str(exc))
        options.append(describe(alias, row, candidate))
    return options


def _check_approval(rep: StepReport, step: Any, online: bool) -> None:
    if not isinstance(step, Mapping) or "expected_quote" not in step:
        return
    expected = step["expected_quote"]
    if rep.op not in {"generate_image", "generate_video"} or not isinstance(expected, str) or not expected.strip():
        rep.fail("Provide a quote ID for image or video generation.", field_name="expected_quote")
    elif online and expected != rep.quote_id:
        rep.fail("Quote changed or unavailable. Confirm a fresh quote before submitting.",
                 field_name="expected_quote")
        rep.errors[-1]["reason"] = "quote_changed"
    elif not online:
        rep.warnings.append("Offline validation cannot confirm expected_quote.")


def preflight_steps(
    steps: Sequence[Any],
    *,
    models: Sequence[ModelVariant] | None = None,
    valid_keys: Mapping[str, Collection[str] | None] | None = None,
    service_tier: int | None = None,
    paygate_tier: int | None = None,
    max_credits: int | None = None,
    base_dir: str | Path | None = None,
    check_local_files: bool = True,
    require_plan: bool = False,
    compare_models: bool = False,
) -> dict[str, Any]:
    """Validate and price a batch plan without uploading, submitting or spending credits.

    ``models`` / ``valid_keys`` come from Flow's read-only model catalog; pass ``None`` to
    plan fully offline (model keys are then checked against the built-in aliases only and
    costs are reported as unknown). ``base_dir`` resolves relative local file paths; set
    ``check_local_files=False`` where the planner must not probe the filesystem (remote MCP).
    """
    if not isinstance(steps, Sequence) or isinstance(steps, (str, bytes)) or not steps:
        raise ValidationError("steps must be a non-empty list of batch step objects.")
    keys = valid_keys or {}
    root = Path(base_dir).expanduser() if base_dir is not None else Path.cwd()
    seen_ids: set[str] = set()
    reports: list[StepReport] = []
    paid = omni_paid(service_tier, paygate_tier)
    has_prev = False
    for index, step in enumerate(steps):
        rep = _check_step(
            index, step, seen_ids=seen_ids, has_prev=has_prev, valid_keys=keys,
            service_tier=None if paid else service_tier, base_dir=root if check_local_files else None
        )
        conditional = service_tier is None and paygate_tier is None and models is None and not require_plan
        _assess(rep, step, models, service_tier, paid, conditional)
        _check_approval(rep, step, models is not None or require_plan)
        if compare_models and rep.op in GENERATION_OPS:
            rep.options = _options(rep, step, keys, models, service_tier, paid, conditional)
        if rep.step_id:
            seen_ids.add(rep.step_id)
        has_prev = has_prev or (rep.op in _PRODUCING_OPS)
        reports.append(rep)
    if compare_models:
        compare(reports, models is not None, max_credits)
    result = _summarize(reports, models_loaded=models is not None, max_credits=max_credits)
    if compare_models:
        result["documentation"] = dict(DOCUMENTATION)
    return result


def _summarize(reports: list[StepReport], *, models_loaded: bool, max_credits: int | None) -> dict[str, Any]:
    known = sum(r.estimated_credits or 0 for r in reports if r.ok)
    # An unavailable model must never turn an unverifiable budget into a zero-cost pass.
    unknown = [
        r.index for r in reports
        if r.estimated_credits is None and (r.ok or r.catalog_status in ("not_listed", "disabled"))
    ]
    ok = all(r.ok for r in reports)
    budget: dict[str, Any] = {"max_credits": max_credits, "status": "not_set"}
    if max_credits is not None:
        if known > max_credits:
            budget["status"] = "over_budget"
        elif unknown or not ok:
            budget["status"] = "unverifiable"  # fail closed, like the SDK's budget guard
        else:
            budget["status"] = "within_budget"
    if budget["status"] in ("over_budget", "unverifiable"):
        ok = False
    return {
        "ok": ok,
        "catalog_loaded": models_loaded,
        "steps": [asdict(r) for r in reports],
        "total_known_credits": known,
        "unknown_cost_steps": unknown,
        "budget": budget,
        "submits_nothing": True,
    }


async def preflight_with_client(
    client: Any,
    steps: Sequence[Any],
    *,
    max_credits: int | None = None,
    base_dir: str | Path | None = None,
    check_local_files: bool = True,
    require_session: bool = False,
    compare_models: bool = False,
) -> dict[str, Any]:
    """``preflight_steps`` with Flow's model catalog and service tier loaded through ``client``.

    Read only the model catalog and credit balance. Propagate risk, quota and rate
    stops to the caller. Set require_session for interactive tools that must surface
    sign-in failures. Other catalog errors retain local validation diagnostics.
    """
    models: list[ModelVariant] | None = None
    keys: dict[str, set[str]] | None = None
    tier: int | None = None
    paygate: int | None = None
    read_at: str | None = None
    catalog_error: dict[str, Any] | None = None
    try:
        loaded: list[ModelVariant] = list(await client.list_models())
        read_at = datetime.now(timezone.utc).isoformat()
        models = loaded
        keys = {}
        for m in loaded:
            keys.setdefault(m.kind, set()).add(m.key)
        credits = await client.get_credits()
        tier = credits.service_tier
        paygate = getattr(credits, "paygate_tier", None)
    except (QuotaExceededError, RateLimitedError, RiskChallengedError):
        raise
    except GFlowError as exc:
        if require_session and isinstance(exc, AuthError):
            raise
        catalog_error = exc.to_error_payload()["error"]
    report = preflight_steps(
        steps,
        models=models,
        valid_keys=keys,
        service_tier=tier, paygate_tier=paygate,
        max_credits=max_credits,
        base_dir=base_dir,
        check_local_files=check_local_files, require_plan=True, compare_models=compare_models,
    )
    if compare_models and models is not None:
        report["catalog_read_at"] = read_at
    report["service_tier"] = tier
    if catalog_error is not None:
        report["catalog_error"] = catalog_error
    return report

