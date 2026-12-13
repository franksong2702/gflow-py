"""Inspect and explicitly reconcile CLI batch checkpoints without submitting."""
from __future__ import annotations

from typing import Any

import click

from .._batch_resolution import check_action, check_outputs, settled_outcome, verify_media
from .._stats import event
from ..exceptions import ValidationError
from ..paths import _atomic_write_json, get_active_profile, load_context
from ..preflight import _generation_count
from ._batch_state import checkpoint_path, exclusive_checkpoint, read_checkpoint
from ._common import CliState, _emit_json, _run, cli
from ._render_checkpoint import _digest, fingerprint, reconcile
from .batch import _RENDERS, _cached_id, _load_manifest, _resolve_batch_var

Row = dict[str, Any]


def _project(doc: Row, profile: str, key: str, title: str) -> str | None:
    row = doc.get("projects", {}).get(profile, {}).get(key)
    return row["id"] if row and row["signature"] == fingerprint({"title": title}, str) else None


def _steps(manifest: Row) -> list[tuple[str, str, Row]]:
    result = []
    seen = set()
    for i, step in enumerate(manifest["steps"]):
        if not isinstance(step, dict) or not isinstance(step.get("op"), str):
            raise ValidationError("Invalid batch step.")
        key = str(step["step_id"]).strip() if step.get("step_id") else f"step_{i}"
        if not key or key in seen:
            raise ValidationError("Provide distinct step IDs.")
        seen.add(key)
        result.append((key, step["op"].strip().lower().replace("-", "_"), step))
    return result


def _inspect(doc: Row, manifest: Row, profile: str, project: str | None) -> Row:
    active = load_context(profile).get("project_id") or "_active_"
    current = project or manifest.get("project_id")
    if manifest.get("create_project"):
        current = _project(doc, profile, "root", str(manifest["create_project"]))
        if not current:
            return {"status": "pending", "current_step": None}
    variables: dict[str, str] = {}
    prev = None
    revision = _digest([profile, current, active, manifest, doc])
    for key, op, step in _steps(manifest):
        if op == "create_project":
            current = _project(doc, profile, "step:" + key, str(step.get("title") or "Untitled project"))
            prev = current
        else:
            pid = _resolve_batch_var(step.get("project_id"), variables, prev) or current or active
            row = doc["scopes"].get(f"{profile}:{pid}", {}).get(key)
            if row and op in _RENDERS and row.get("state") in {"uncertain", "failed"}:
                signature = fingerprint(step, lambda v: _resolve_batch_var(v, variables, prev))
                return _blocked(row, key, op, step, signature, pid, revision)
            prev = _cached_id(step, op, row, variables, prev) if row else None
        if not prev:
            return {"status": "pending", "current_step": key}
        if step.get("step_id"):
            variables[key] = prev
    return {"status": "completed", "current_step": None}


def _blocked(row: Row, key: str, op: str, step: Row, signature: str, pid: str, revision: str) -> Row:
    if row.get("fingerprint") != signature or row.get("op") != step["op"]:
        raise ValidationError("Blocked inputs changed. Inspect the original manifest before resolving.")
    count = 1 if op in ("extend", "extend_video") else _generation_count(step)
    if row["state"] == "failed" and settled_outcome(
        row.get("media_ids", []), count, row.get("failed_media_ids", []), row.get("completed_media_ids", [])
    ) != "failed":
        raise reconcile()
    return dict(status=row["state"], current_step=key, revision=revision, project_id=pid,
                media_ids=row.get("media_ids", []), completed_media_ids=row.get("completed_media_ids", []),
                count=count, op=op)


def _used(bucket: Row, key: str) -> set[str]:
    used = set()
    for name, row in bucket.items():
        if name != key:
            used.update(row.get("media_ids", []))
            used.update(it["id"] for it in row.get("items", []) if isinstance(it, dict) and it.get("id"))
            if row.get("media_id"):
                used.add(row["media_id"])
    return used


async def _apply(state: CliState, info: Row, bucket: Row, action: str, ids: list[str], partial: bool) -> None:
    check_action(info["status"], action)
    key = info["current_step"]
    if action != "found":
        if ids or partial:
            raise ValidationError("Only found accepts media IDs or partial results.")
        if info["completed_media_ids"]:
            raise ValidationError("Successful media are recorded. Verify them with found before continuing.")
        del bucket[key]
        return
    pid = info["project_id"]
    if not isinstance(pid, str) or pid == "_active_" or not pid.strip():
        raise ValidationError("Cannot verify results without a recorded project ID.")
    check_outputs(ids, info["count"], partial, _used(bucket, key))
    state.check_write(render=False)
    async with state.make_client() as client:
        kind = "image" if info["op"] == "generate_image" else "video"
        await verify_media(pid, kind, ids, client.get_media, lambda project: client.get_project_contents(project))
    bucket[key].update(state="completed", media_ids=ids, media_id=ids[0], files={},
                       completed_media_ids=ids, failed_media_ids=[], accepted_partial=len(ids) < info["count"])


async def _inspect_file(state: CliState, source: str, project: str | None) -> Row:
    manifest = _load_manifest(source)
    path = checkpoint_path(manifest, source)
    if path is None:
        raise ValidationError("Provide a file manifest or state_file.")
    return _inspect(read_checkpoint(path), manifest, get_active_profile(state.profile), project)


async def _resolve(state: CliState, source: str, project: str | None, step: str,
                   revision: str, action: str, ids: list[str], partial: bool) -> Row:
    manifest = _load_manifest(source)
    path = checkpoint_path(manifest, source)
    if path is None:
        raise ValidationError("Provide a file manifest or state_file.")
    profile = state.profile = get_active_profile(state.profile)
    with exclusive_checkpoint(path):
        doc = read_checkpoint(path)
        info = _inspect(doc, manifest, profile, project)
        if info.get("revision") != revision or info["current_step"] != step:
            raise ValidationError("Stale revision or wrong step. Read batch-status first.")
        bucket = doc["scopes"][f"{profile}:{info['project_id']}"]
        await _apply(state, info, bucket, action, ids, partial)
        latest = manifest if source.strip() == "-" else _load_manifest(source)
        if _inspect(read_checkpoint(path), latest, profile, project) != info:
            raise reconcile()
        _atomic_write_json(path, doc)
        event(profile, "resolved_" + action)
        return {"step_id": step, "status": "completed" if action == "found" else "pending",
                "submitted": False, "action": action}


@cli.command("batch-status")
@click.argument("manifest")
@click.option("-P", "--project")
@click.pass_obj
def batch_status(state: CliState, manifest: str, project: str | None) -> None:
    """Read the first incomplete step and its revision locally, without opening a session."""
    _emit_json(_run(_inspect_file(state, manifest, project)))


@cli.command("batch-resolve")
@click.argument("manifest")
@click.option("-P", "--project")
@click.option("--step", required=True)
@click.option("--expected-revision", required=True)
@click.option("--action", type=click.Choice(["found", "missing", "retry"]), required=True)
@click.option("--media-id", multiple=True)
@click.option("--accept-partial", is_flag=True)
@click.pass_obj
def batch_resolve(state: CliState, manifest: str, project: str | None, step: str, expected_revision: str,
                  action: str, media_id: tuple[str, ...], accept_partial: bool) -> None:
    """Verify found IDs, confirm missing work or reopen failures. Never submit. A later resume may spend credits."""
    _emit_json(_run(_resolve(state, manifest, project, step, expected_revision, action, list(media_id), accept_partial)))
