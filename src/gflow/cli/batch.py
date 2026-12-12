"""Single-session batch pipeline command."""

from __future__ import annotations

from contextlib import AsyncExitStack
import json
import sys
from uuid import uuid4
from pathlib import Path
from typing import Any

import click

from .._stats import event, workflow
from ..client import FlowClient
from .._validate import check_image_options, check_image_references
from .._budget import resolve_max_credits
from ..exceptions import GFlowError, ValidationError
from ..preflight import _generation_count, _video_duration, preflight_steps, preflight_with_client
from ..paths import (
    _atomic_write_json,
    get_active_profile,
    load_context,
    save_context,
)


from ._common import CliState, _emit_json, _run, cli, console
from ._downloads import output_file_at, serialize_results


# ── Single-Session Batch Pipeline Command ────────────────────────────────────


def _check_image_steps(steps: list[Any]) -> None:
    for index, step in enumerate(steps):
        if isinstance(step, dict) and str(step.get("op")).strip().lower().replace("-", "_") == "generate_image":
            try:
                check_image_options(step)
                refs = step.get("refs", step.get("references")) or []
                check_image_references(str(step.get("model") or "3"), len(refs))
            except ValidationError as exc:
                raise ValidationError(f"Step #{index}: {exc}") from exc


def _resolve_batch_var(value: Any, step_vars: dict[str, str], prev_id: str | None) -> Any:
    """Resolve ``$step_id``, ``${step_id}``, or ``$prev`` placeholders in batch step fields."""
    if isinstance(value, list):
        return [_resolve_batch_var(v, step_vars, prev_id) for v in value]
    if not isinstance(value, str) or not value.startswith("$"):
        return value
    token = value[2:-1].strip() if (value.startswith("${") and value.endswith("}")) else value[1:].strip()
    if token == "prev":
        if not prev_id:
            raise ValidationError("Batch step referenced '$prev' before any prior step produced an ID.")
        return prev_id
    if token not in step_vars:
        known = ", ".join(sorted(step_vars)) or "none"
        raise ValidationError(f"Unknown batch step variable {value!r} (defined step_ids: {known}).")
    return step_vars[token]


def _batch_file_sig(path_like: str | Path) -> str | None:
    p = Path(str(path_like)).expanduser()
    try:
        if not p.is_file():
            return None
        st = p.stat()
        return f"{p.resolve()}:{st.st_size}:{st.st_mtime_ns}"
    except OSError:
        return None


def _has_complete_output(path: Path, count: int) -> bool:
    if path.is_dir():
        return False
    paths = [output_file_at(path, i) for i in range(1, count + 1)]
    complete = [p.is_file() and p.stat().st_size > 0 for p in paths]
    if any(complete) and not all(complete):
        raise ValidationError(
            f"Only {sum(complete)} of {count} outputs found for {path}. "
            "Restore the missing files or set skip_existing=false on this step to regenerate all outputs."
        )
    return all(complete)


_RENDERS = {"generate_image", "generate_video", "extend", "extend_video", "edit", "edit_video"}


def _load_manifest(manifest_path: str) -> dict[str, Any]:
    try:
        raw_text = (
            sys.stdin.read()
            if manifest_path.strip() == "-"
            else Path(manifest_path).expanduser().read_text(encoding="utf-8")
        )
        manifest = json.loads(raw_text)
    except (OSError, ValueError) as exc:
        raise ValidationError(f"Invalid batch manifest {manifest_path!r}: {exc}") from exc
    if not isinstance(manifest, dict) or not isinstance(manifest.get("steps"), list) or not manifest["steps"]:
        raise ValidationError("Batch manifest must be a JSON object with a non-empty 'steps' list.")
    return manifest


def _dry_run(state: CliState, manifest_path: str, offline: bool) -> None:
    """Plan the manifest without uploading, submitting or spending credits."""
    manifest = _load_manifest(manifest_path)
    base_dir = Path.cwd() if manifest_path.strip() == "-" else Path(manifest_path).expanduser().resolve().parent
    max_credits = resolve_max_credits(None)

    async def _plan() -> dict[str, Any]:
        if offline:
            return preflight_steps(manifest["steps"], max_credits=max_credits, base_dir=base_dir)
        state.check_write(render=False)  # Honor profile risk stops before online planning.
        async with state.make_client() as client:
            return await preflight_with_client(
                client, manifest["steps"], max_credits=max_credits, base_dir=base_dir, require_session=True,
            )

    report = _run(_plan())
    if state.as_json:
        _emit_json(report)
    else:
        _print_plan(report)
    if not report["ok"]:
        sys.exit(2)


def _print_plan(report: dict[str, Any]) -> None:
    head = "[bold green]Plan OK[/bold green]" if report["ok"] else "[bold red]Plan has problems[/bold red]"
    console.print(f"{head} (nothing was uploaded or submitted)")
    for row in report["steps"]:
        sid = f" [{row['step_id']}]" if row.get("step_id") else ""
        cost = row["estimated_credits"] if row["estimated_credits"] is not None else "?"
        key = f" {row['model_key']}" if row.get("model_key") else ""
        mark = "✓" if row["ok"] else "✗"
        console.print(f"  {mark} #{row['index']} {row['op']}{sid}{key}  credits: {cost}")
        for err in row["errors"]:
            console.print(f"      [red]error:[/red] {err['message']}")
        for warn in row["warnings"]:
            console.print(f"      [yellow]warning:[/yellow] {warn}")
    unknown = report["unknown_cost_steps"]
    console.print(
        f"Known cost: {report['total_known_credits']} credits"
        + (f"; unknown for steps {unknown}" if unknown else "")
        + f"; budget: {report['budget']['status']}"
    )
    if report.get("catalog_error"):
        console.print(f"[yellow]Model catalog unavailable:[/yellow] {report['catalog_error'].get('message')}")


@cli.command("batch")
@click.argument("manifest_path")
@click.option(
    "-P",
    "--project",
    default=None,
    help="Project ID override (takes precedence over manifest 'project_id' and active project).",
)
@click.option(
    "--resume/--no-resume",
    default=False,
    show_default=True,
    help="Skip already-rendered output files and reuse cached step_id media IDs from sidecar state.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Check and price every step without uploading, submitting or spending credits. Exits 2 if a step would fail.",
)
@click.option(
    "--offline",
    is_flag=True,
    help="With --dry-run: skip the read-only model-catalog lookup (costs are then reported as unknown).",
)
@click.pass_obj
def cmd_batch(
    state: CliState, manifest_path: str, project: str | None, resume: bool, dry_run: bool, offline: bool
) -> None:
    """Execute multiple uploads and chained generations sequentially in ONE warm browser session.

    Pass a JSON manifest file path (or '-' for stdin) containing ``{"steps": [...]}``.
    Steps can set ``"step_id": "kf1"`` and later steps can reference ``"$kf1"`` or ``"$prev"``
    in ``base_image``, ``start_frame``, ``end_frame``, ``refs``, or ``video_media_id``.
    Pass ``--resume`` (or ``"resume": true`` in manifest) for step-level idempotent resume.
    Pass ``--dry-run`` to check and price the plan first without submitting anything.
    """
    if dry_run:
        _dry_run(state, manifest_path, offline)
        return
    if offline:
        raise click.UsageError("--offline only applies together with --dry-run.")

    async def _do() -> dict[str, Any]:
        manifest = _load_manifest(manifest_path)

        steps: list[Any] = manifest["steps"]
        # Avoid creating a project or uploading inputs for a blocked render plan.
        state.check_write(render=any(
            isinstance(step, dict) and str(step.get("op")).strip().lower().replace("-", "_") in _RENDERS
            for step in steps
        ))
        _check_image_steps(steps)
        prof = get_active_profile(state.profile)
        step_vars: dict[str, str] = {}
        step_results: list[dict[str, Any]] = []
        prev_id: str | None = None
        current_pid: str | None = project or manifest.get("project_id")
        active_ctx_pid: str | None = load_context(prof).get("project_id")

        manifest_resume = bool(manifest.get("resume", False))
        any_step_skip = any(isinstance(s, dict) and "skip_existing" in s for s in steps)
        persist_state = bool(resume or manifest_resume or manifest.get("state_file") or any_step_skip)

        sidecar_path: Path | None = None
        if persist_state:
            if manifest.get("state_file"):
                sidecar_path = Path(str(manifest["state_file"])).expanduser()
            elif manifest_path.strip() != "-":
                sidecar_path = Path(f"{Path(manifest_path).expanduser()}.state.json")

        state_doc: dict[str, Any] = {"scopes": {}}
        if sidecar_path is not None and sidecar_path.is_file():
            try:
                loaded_state = json.loads(sidecar_path.read_text(encoding="utf-8"))
                if isinstance(loaded_state, dict) and isinstance(loaded_state.get("scopes"), dict):
                    state_doc = loaded_state
            except (OSError, ValueError):
                pass

        def _scope_key_for(pid_val: str | None) -> str:
            effective = pid_val or active_ctx_pid or "_active_"
            return f"{prof}:{effective}"

        def _persist_step_state(scope_k: str, skey: str, record: dict[str, Any]) -> None:
            if sidecar_path is None:
                return
            scopes = state_doc.setdefault("scopes", {})
            bucket = scopes.setdefault(scope_k, {})
            bucket[skey] = record
            _atomic_write_json(sidecar_path, state_doc, mode=0o600)

        async with AsyncExitStack() as stack:
            lazy_client: FlowClient | None = None

            async def _get_client() -> FlowClient:
                nonlocal lazy_client
                if lazy_client is None:
                    lazy_client = await stack.enter_async_context(state.make_client())
                return lazy_client

            if manifest.get("create_project"):
                client = await _get_client()
                proj = await client.create_project(str(manifest["create_project"]))
                current_pid = proj.id
                if manifest.get("use_project"):
                    ctx = load_context(prof)
                    ctx["project_id"] = proj.id
                    ctx["project_title"] = proj.title
                    save_context(ctx, prof)

            for idx, step in enumerate(steps):
                if not isinstance(step, dict) or not isinstance(step.get("op"), str):
                    raise ValidationError(f"Batch step #{idx} must be an object with a string 'op' field.")
                op = step["op"].strip().lower().replace("-", "_")
                step_id = str(step["step_id"]).strip() if step.get("step_id") else None
                skey = step_id or f"step_{idx}"
                eff_pid = _resolve_batch_var(step.get("project_id"), step_vars, prev_id) or current_pid
                scope_k = _scope_key_for(str(eff_pid) if eff_pid else None)
                scope_bucket: dict[str, Any] = state_doc.get("scopes", {}).get(scope_k, {})
                should_try_skip = (
                    bool(step.get("skip_existing"))
                    if "skip_existing" in step
                    else bool(resume or manifest_resume)
                )

                try:
                    count = _generation_count(step) if op in ("generate_image", "generate_video") else 1
                    # 1. Resume generation/edit steps only when every output is present.
                    if should_try_skip and op in _RENDERS:
                        out_raw = step.get("output")
                        if isinstance(out_raw, str) and out_raw.strip():
                            out_file = Path(out_raw).expanduser()
                            if _has_complete_output(out_file, count):
                                cached_rec = scope_bucket.get(skey)
                                cached_mid = (
                                    str(cached_rec["media_id"])
                                    if isinstance(cached_rec, dict) and cached_rec.get("media_id")
                                    else None
                                )
                                produced_id_skip = cached_mid or str(out_file)
                                entry_skip: dict[str, Any] = {
                                    "index": idx,
                                    "op": op,
                                    "step_id": step_id,
                                    "media_id": produced_id_skip,
                                    "saved_path": str(out_file),
                                    "skipped": True,
                                }
                                prev_id = produced_id_skip
                                if step_id:
                                    step_vars[step_id] = produced_id_skip
                                event(prof, "output_reused")
                                step_results.append(entry_skip)
                                continue

                    # 2. Resume check for upload steps with unchanged local source signature in same project scope
                    if should_try_skip and op in ("upload", "upload_image", "upload_video"):
                        if op in ("upload", "upload_image") and "paths" in step:
                            raw_paths = step["paths"]
                            src_sig = (
                                "|".join(sig or "?" for sig in (_batch_file_sig(x) for x in raw_paths))
                                if isinstance(raw_paths, list) and raw_paths
                                else None
                            )
                        else:
                            single_p = step.get("path") or step.get("file_path")
                            src_sig = _batch_file_sig(single_p) if single_p else None
                        cached_up = scope_bucket.get(skey)
                        if (
                            src_sig
                            and "?" not in src_sig
                            and isinstance(cached_up, dict)
                            and cached_up.get("op") == op
                            and cached_up.get("source_sig") == src_sig
                            and cached_up.get("media_id")
                        ):
                            produced_up = str(cached_up["media_id"])
                            entry_up: dict[str, Any] = {
                                "index": idx,
                                "op": op,
                                "step_id": step_id,
                                "media_id": produced_up,
                                "skipped": True,
                            }
                            if "items" in cached_up:
                                entry_up["items"] = cached_up["items"]
                            if "item" in cached_up:
                                entry_up["item"] = cached_up["item"]
                            prev_id = produced_up
                            if step_id:
                                step_vars[step_id] = produced_up
                            step_results.append(entry_up)
                            continue

                    state.check_write(render=op in _RENDERS)
                    client = await _get_client()

                    if op == "create_project":
                        proj = await client.create_project(str(step.get("title") or "Untitled project"))
                        current_pid = proj.id
                        if step.get("use"):
                            ctx = load_context(prof)
                            ctx["project_id"] = proj.id
                            ctx["project_title"] = proj.title
                            save_context(ctx, prof)
                        produced_id: str | None = proj.id
                        entry: dict[str, Any] = {"index": idx, "op": op, "step_id": step_id, "project": proj.to_dict()}
                    elif op in ("upload", "upload_image"):
                        if "paths" in step:
                            paths = step["paths"]
                            if not isinstance(paths, list) or not paths:
                                raise ValidationError(f"Step #{idx} ({op}): 'paths' must be a non-empty list.")
                            items = await client.upload_images(eff_pid, paths)
                            produced_id = items[0].id
                            serialized_items = [it.to_dict() for it in items]
                            entry = {
                                "index": idx,
                                "op": op,
                                "step_id": step_id,
                                "media_id": produced_id,
                                "items": serialized_items,
                            }
                            sig_multi = "|".join(sig or "?" for sig in (_batch_file_sig(x) for x in paths))
                            _persist_step_state(
                                scope_k,
                                skey,
                                {"op": op, "media_id": produced_id, "source_sig": sig_multi, "items": serialized_items},
                            )
                        else:
                            p = step.get("path") or step.get("file_path")
                            if not p:
                                raise ValidationError(f"Step #{idx} ({op}): missing 'path' or 'paths'.")
                            it = await client.upload_image(eff_pid, str(p))
                            produced_id = it.id
                            item_dict = it.to_dict()
                            entry = {"index": idx, "op": op, "step_id": step_id, "media_id": it.id, "item": item_dict}
                            _persist_step_state(
                                scope_k,
                                skey,
                                {"op": op, "media_id": it.id, "source_sig": _batch_file_sig(p), "item": item_dict},
                            )
                    elif op == "upload_video":
                        p = step.get("path") or step.get("file_path")
                        if not p:
                            raise ValidationError(f"Step #{idx} ({op}): missing 'path'.")
                        it = await client.upload_video(
                            eff_pid,
                            str(p),
                            trim_start_seconds=step.get("trim_start"),
                            trim_end_seconds=step.get("trim_end"),
                            wait=bool(step.get("wait", True)),
                        )
                        produced_id = it.id
                        item_dict = it.to_dict()
                        entry = {"index": idx, "op": op, "step_id": step_id, "media_id": it.id, "item": item_dict}
                        _persist_step_state(
                            scope_k,
                            skey,
                            {"op": op, "media_id": it.id, "source_sig": _batch_file_sig(p), "item": item_dict},
                        )
                    elif op == "generate_image":
                        refs_raw = step.get("refs", step.get("references"))
                        refs_resolved = _resolve_batch_var(refs_raw, step_vars, prev_id) if refs_raw else None
                        base_resolved = _resolve_batch_var(step.get("base_image"), step_vars, prev_id)
                        items = await client.generate_image(
                            eff_pid,
                            str(step.get("prompt") or ""),
                            model=str(step.get("model") or "3"),
                            aspect_ratio=str(step.get("aspect") or step.get("aspect_ratio") or "16:9"),
                            count=count,
                            references=refs_resolved,
                            base_image=base_resolved,
                            seed=step.get("seed"),
                            wait=bool(step.get("wait", True)),
                        )
                        out_items = await serialize_results(
                            client, items, download=bool(step.get("download")), output=step.get("output")
                        )
                        produced_id = items[0].id if items else None
                        entry = {"index": idx, "op": op, "step_id": step_id, "media_id": produced_id, "items": out_items}
                        if produced_id:
                            _persist_step_state(scope_k, skey, {"op": op, "media_id": produced_id, "output": step.get("output")})
                    elif op == "generate_video":
                        refs_raw = step.get("refs", step.get("references"))
                        refs_resolved = _resolve_batch_var(refs_raw, step_vars, prev_id) if refs_raw else None
                        sf = _resolve_batch_var(step.get("start_frame"), step_vars, prev_id)
                        ef = _resolve_batch_var(step.get("end_frame"), step_vars, prev_id)
                        items = await client.generate_video(
                            eff_pid,
                            str(step.get("prompt") or ""),
                            model=str(step.get("model") or "fast"),
                            aspect_ratio=str(step.get("aspect") or step.get("aspect_ratio") or "16:9"),
                            resolution=str(step.get("resolution") or "720p"),
                            duration_seconds=_video_duration(step),
                            count=count,
                            start_frame=sf,
                            end_frame=ef,
                            references=refs_resolved,
                            scene_id=_resolve_batch_var(step.get("scene_id"), step_vars, prev_id),
                            seed=step.get("seed"),
                            wait=bool(step.get("wait", True)),
                        )
                        out_items = await serialize_results(
                            client, items, download=bool(step.get("download")), output=step.get("output")
                        )
                        produced_id = items[0].id if items else None
                        entry = {"index": idx, "op": op, "step_id": step_id, "media_id": produced_id, "items": out_items}
                        if produced_id:
                            _persist_step_state(scope_k, skey, {"op": op, "media_id": produced_id, "output": step.get("output")})
                    elif op == "frame_save":
                        vid_id = _resolve_batch_var(step.get("video_media_id"), step_vars, prev_id)
                        if not vid_id:
                            raise ValidationError(f"Step #{idx} (frame_save): missing 'video_media_id'.")
                        ts = float(step.get("at", step.get("timestamp", 0.0)))
                        it = await client.save_video_frame(eff_pid, str(vid_id), ts)
                        produced_id = it.id
                        entry = {"index": idx, "op": op, "step_id": step_id, "media_id": it.id, "item": it.to_dict()}
                        _persist_step_state(scope_k, skey, {"op": op, "media_id": it.id})
                    elif op in ("extend", "extend_video"):
                        vid_id = _resolve_batch_var(step.get("video_media_id"), step_vars, prev_id)
                        if not vid_id:
                            raise ValidationError(f"Step #{idx} ({op}): missing 'video_media_id'.")
                        refs_raw = step.get("refs", step.get("references"))
                        refs_resolved = _resolve_batch_var(refs_raw, step_vars, prev_id) if refs_raw else None
                        items = await client.extend_video(
                            eff_pid,
                            str(vid_id),
                            str(step.get("prompt") or ""),
                            model=str(step.get("model") or "fast"),
                            aspect_ratio=str(step.get("aspect") or step.get("aspect_ratio") or "16:9"),
                            resolution=str(step.get("resolution") or "720p"),
                            duration_seconds=_video_duration(step),
                            references=refs_resolved,
                            wait=bool(step.get("wait", True)),
                        )
                        out_items = await serialize_results(
                            client, items, download=bool(step.get("download")), output=step.get("output")
                        )
                        produced_id = items[0].id if items else None
                        entry = {"index": idx, "op": op, "step_id": step_id, "media_id": produced_id, "items": out_items}
                        if produced_id:
                            _persist_step_state(scope_k, skey, {"op": op, "media_id": produced_id, "output": step.get("output")})
                    elif op in ("edit", "edit_video"):
                        vid_src = _resolve_batch_var(step.get("video") or step.get("video_media_id"), step_vars, prev_id)
                        if not vid_src:
                            raise ValidationError(f"Step #{idx} ({op}): missing 'video' or 'video_media_id'.")
                        refs_raw = step.get("refs", step.get("references"))
                        refs_resolved = _resolve_batch_var(refs_raw, step_vars, prev_id) if refs_raw else None
                        items = await client.edit_video(
                            eff_pid,
                            str(vid_src),
                            str(step.get("prompt") or ""),
                            model=str(step.get("model") or "omni"),
                            aspect_ratio=step.get("aspect") or step.get("aspect_ratio"),
                            resolution=str(step.get("resolution") or "720p"),
                            start_time_seconds=step.get("start_time_seconds"),
                            end_time_seconds=step.get("end_time_seconds"),
                            references=refs_resolved,
                            seed=step.get("seed"),
                            wait=bool(step.get("wait", True)),
                        )
                        out_items = await serialize_results(
                            client, items, download=bool(step.get("download")), output=step.get("output")
                        )
                        produced_id = items[0].id if items else None
                        entry = {"index": idx, "op": op, "step_id": step_id, "media_id": produced_id, "items": out_items}
                        if produced_id:
                            _persist_step_state(scope_k, skey, {"op": op, "media_id": produced_id, "output": step.get("output")})
                    else:
                        raise ValidationError(
                            f"Unsupported batch op {op!r} at step #{idx}. Supported: create_project, upload, "
                            "upload_video, generate_image, generate_video, frame_save, extend_video, edit_video."
                        )
                except GFlowError as exc:
                    exc.details = {
                        **exc.details,
                        "failed_step_index": idx,
                        "failed_step_id": step_id,
                        "step_ids": dict(step_vars),
                        "completed_steps": list(step_results),
                    }
                    raise

                if produced_id:
                    prev_id = produced_id
                    if step_id:
                        step_vars[step_id] = produced_id
                step_results.append(entry)

        return {
            "ok": True,
            "project_id": current_pid,
            "skipped_count": sum(1 for r in step_results if r.get("skipped")),
            "step_ids": step_vars,
            "results": step_results,
        }

    profile = get_active_profile(state.profile)
    run_id = uuid4().hex
    workflow(profile, run_id, "cli", "started", start=True)
    try:
        result = _run(_do())
    except BaseException:
        workflow(profile, run_id, "cli", "stopped")
        raise
    workflow(profile, run_id, "cli", "returned", reused=bool(result["skipped_count"]))
    if state.as_json:
        _emit_json(result)
        return
    console.print(
        f"[bold green]Batch completed![/bold green] "
        f"({len(result['results'])} steps, {result['skipped_count']} skipped)"
    )
    for row in result["results"]:
        sid_label = f" [{row['step_id']}]" if row.get("step_id") else ""
        skip_label = " [dim](skipped)[/dim]" if row.get("skipped") else ""
        mid_label = f" -> [cyan]{row.get('media_id') or row.get('project', {}).get('id', '-')}[/cyan]"
        console.print(f"  #{row['index']} {row['op']}{sid_label}{mid_label}{skip_label}")
