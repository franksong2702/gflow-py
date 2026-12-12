"""Scene Builder timelines and MP4 export."""

from __future__ import annotations

import asyncio
from .._polling import poll_delays
import time
from typing import Any
from pathlib import Path

from .._proto import (
    RPC_ADD_SCENE_CLIPS,
    RPC_CREATE_SCENE,
    RPC_EXPORT_SCENE_POLL,
    RPC_EXPORT_SCENE_START,
    RPC_GET_SCENE,
    RPC_REORDER_SCENE_CLIPS,
    RPC_UPDATE_SCENE_META,
    build_add_scene_clips_req,
    build_create_scene_req,
    build_export_scene_start_req,
    build_get_scene_req,
    build_rename_scene_req,
    build_set_scene_clips_req,
    jspb_msg,
    parse_create_or_get_scene,
    parse_get_scene_response,
)

from ..exceptions import (
    AuthError,
    GenerationError,
    GFlowError,
    QuotaExceededError,
    RateLimitedError,
    RiskChallengedError,
    NotFoundError,
    ValidationError,
)
from ..paths import get_default_output_dir
from ..types import (
    Scene,
    SceneClip,
)


from ._base import ClientBase


_ACCOUNT_STOPS = (AuthError, QuotaExceededError, RateLimitedError, RiskChallengedError)


class _SceneMixin(ClientBase):
    # ── Scene Builder (Create / List / Add Clips / Reorder / Trim / Remove / Export MP4) ──

    async def list_scenes(self, project_id: str | None = None) -> list[Scene]:
        contents = await self.get_project_contents(project_id)
        for s in contents.scenes:
            self._scene_meta_cache[s.id] = (s.title, s.aspect_ratio)
        return contents.scenes

    async def _enrich_scene_clips(self, project_id: str, clips: list[SceneClip]) -> list[SceneClip]:
        if not clips or all(c.primary_media_id and c.duration_seconds for c in clips):
            return clips
        contents = await self.get_project_contents(project_id)
        wf_primary = {w.id: w.primary_media_id for w in contents.workflows if w.primary_media_id}
        media_by_id = {m.id: m for m in contents.media}
        wf_media = {m.workflow_id: m for m in contents.media if m.workflow_id}

        enriched: list[SceneClip] = []
        for c in clips:
            pmid = (
                c.primary_media_id
                or wf_primary.get(c.workflow_id)
                or (wf_media[c.workflow_id].id if c.workflow_id in wf_media else None)
            )
            dur = c.duration_seconds
            if pmid and dur is None:
                m_obj = media_by_id.get(pmid) or wf_media.get(c.workflow_id)
                if m_obj is None:
                    try:
                        m_obj = await self.get_media(pmid)
                    except _ACCOUNT_STOPS:
                        raise
                    except Exception:
                        m_obj = None
                if m_obj is not None:
                    dur = m_obj.duration_seconds
            enriched.append(
                SceneClip(
                    clip_id=c.clip_id,
                    scene_id=c.scene_id,
                    workflow_id=c.workflow_id,
                    primary_media_id=pmid,
                    position=c.position,
                    duration_seconds=dur,
                    start_time_seconds=c.start_time_seconds,
                    end_time_seconds=c.end_time_seconds,
                )
            )
        return enriched

    async def get_scene(self, project_id: str | None, scene_id: str) -> Scene:
        pid = await self.resolve_project_id(project_id)
        sid = scene_id.strip()
        if not sid:
            raise ValidationError("scene_id must not be empty.")
        raw = await self._rpc.call(
            RPC_GET_SCENE,
            build_get_scene_req(pid, sid),
            source_path=f"/project/{pid}",
        )
        cached_title, cached_aspect = self._scene_meta_cache.get(
            sid, ("Untitled scene", "16:9")
        )
        parsed = parse_get_scene_response(
            pid,
            sid,
            raw,
            title=cached_title,
            aspect_ratio=cached_aspect,
        )
        if parsed is not None:
            if sid not in self._scene_meta_cache:
                for s in await self.list_scenes(pid):
                    if s.id == sid:
                        parsed = Scene(
                            id=parsed.id,
                            project_id=pid,
                            title=s.title,
                            aspect_ratio=s.aspect_ratio,
                            clips=parsed.clips,
                        )
                        break
            enriched_clips = await self._enrich_scene_clips(pid, parsed.clips)
            return Scene(
                id=parsed.id,
                project_id=pid,
                title=parsed.title,
                aspect_ratio=parsed.aspect_ratio,
                clips=enriched_clips,
            )

        # Fallback for newly created empty scenes (0 clips)
        for s in await self.list_scenes(pid):
            if s.id == sid or s.id.startswith(sid):
                return s
        if sid in self._scene_meta_cache:
            return Scene(
                id=sid,
                project_id=pid,
                title=cached_title,
                aspect_ratio=cached_aspect,
                clips=[],
            )
        raise NotFoundError(f"Scene {scene_id!r} not found in project {pid}.")

    async def _resolve_workflow_ids(
        self,
        project_id: str,
        workflow_or_media_ids: list[str],
    ) -> list[str]:
        """Allow callers to pass either `workflow_id` OR `media_id` when adding clips to a Scene."""
        contents = await self.get_project_contents(project_id)
        wf_set = {w.id for w in contents.workflows}
        media_to_wf = {m.id: m.workflow_id for m in contents.media if m.workflow_id}

        resolved: list[str] = []
        for raw_id in workflow_or_media_ids:
            cid = raw_id.strip()
            if cid in wf_set:
                resolved.append(cid)
            elif cid in media_to_wf and media_to_wf[cid]:
                resolved.append(media_to_wf[cid] or cid)
            else:
                # Try live `as29s` media lookup in case it was just generated
                try:
                    m = await self.get_media(cid)
                    if m.workflow_id:
                        resolved.append(m.workflow_id)
                        continue
                except _ACCOUNT_STOPS:
                    raise
                except Exception:
                    pass
                resolved.append(cid)
        return resolved

    async def _refresh_after_write(self, pid: str, sid: str) -> Scene:
        """A successful mutation followed by a failed read must not invite replay."""
        try:
            return await self.get_scene(pid, sid)
        except GFlowError as exc:
            exc.details.update(scene_id=sid, project_id=pid, resume_tool="flow_scene_get", resubmit=False)
            exc.retriable = False
            if exc.next_action in ("retry", "fix_input"):
                exc.next_action = "wait"
            raise

    async def create_scene(
        self,
        project_id: str | None,
        title: str = "Untitled scene",
        *,
        aspect_ratio: str = "16:9",
        clip_ids: list[str] | None = None,
    ) -> Scene:
        pid = await self.resolve_project_id(project_id)
        wf_ids = await self._resolve_workflow_ids(pid, clip_ids) if clip_ids else []
        req = build_create_scene_req(
            pid,
            title=title.strip() or "Untitled scene",
            aspect_ratio=aspect_ratio,
            workflow_ids=wf_ids,
        )
        raw = await self._rpc.call(RPC_CREATE_SCENE, req, source_path=f"/project/{pid}")
        scene = parse_create_or_get_scene(pid, raw)
        if not scene:
            raise GenerationError(f"Unexpected create_scene response: {raw}")
        self._scene_meta_cache[scene.id] = (scene.title, scene.aspect_ratio)
        if wf_ids:
            return await self._refresh_after_write(pid, scene.id)
        return scene

    async def rename_scene(self, project_id: str | None, scene_id: str, new_title: str) -> Scene:
        pid = await self.resolve_project_id(project_id)
        sid = scene_id.strip()
        clean_title = new_title.strip()
        await self._rpc.call(
            RPC_UPDATE_SCENE_META,
            build_rename_scene_req(pid, sid, clean_title),
            source_path=f"/project/{pid}",
        )
        prev_aspect = self._scene_meta_cache.get(sid, ("Untitled scene", "16:9"))[1]
        self._scene_meta_cache[sid] = (clean_title, prev_aspect)
        return await self._refresh_after_write(pid, sid)

    async def add_scene_clips(
        self,
        project_id: str | None,
        scene_id: str,
        clip_ids: list[str],
        *,
        position: int | None = None,
        start_time_seconds: float | None = None,
        end_time_seconds: float | None = None,
    ) -> Scene:
        pid = await self.resolve_project_id(project_id)
        wf_ids = await self._resolve_workflow_ids(pid, clip_ids)
        req = build_add_scene_clips_req(
            pid,
            scene_id.strip(),
            wf_ids,
            position=position,
            start_time_seconds=start_time_seconds,
            end_time_seconds=end_time_seconds,
        )
        await self._rpc.call(RPC_ADD_SCENE_CLIPS, req, source_path=f"/project/{pid}")
        return await self._refresh_after_write(pid, scene_id)

    async def reorder_scene_clip(
        self,
        project_id: str | None,
        scene_id: str,
        from_index: int,
        to_index: int,
    ) -> Scene:
        pid = await self.resolve_project_id(project_id)
        scene = await self.get_scene(pid, scene_id)
        clips = list(scene.clips)
        if not (0 <= from_index < len(clips)) or not (0 <= to_index < len(clips)):
            raise ValidationError(
                f"Clip indices out of range (0..{max(0, len(clips) - 1)}): from={from_index}, to={to_index}"
            )
        moved = clips.pop(from_index)
        clips.insert(to_index, moved)
        await self._rpc.call(
            RPC_REORDER_SCENE_CLIPS,
            build_set_scene_clips_req(pid, scene.id, clips),
            source_path=f"/project/{pid}",
        )
        return await self._refresh_after_write(pid, scene.id)

    async def trim_scene_clip(
        self,
        project_id: str | None,
        scene_id: str,
        clip_index: int,
        *,
        start_time_seconds: float | None = None,
        end_time_seconds: float | None = None,
    ) -> Scene:
        pid = await self.resolve_project_id(project_id)
        scene = await self.get_scene(pid, scene_id)
        clips = list(scene.clips)
        if not (0 <= clip_index < len(clips)):
            raise ValidationError(f"Clip index {clip_index} out of range (0..{max(0, len(clips) - 1)}).")
        old = clips[clip_index]
        clips[clip_index] = SceneClip(
            clip_id=old.clip_id,
            scene_id=scene.id,
            workflow_id=old.workflow_id,
            primary_media_id=old.primary_media_id,
            position=old.position,
            duration_seconds=old.duration_seconds,
            start_time_seconds=start_time_seconds if start_time_seconds is not None else old.start_time_seconds,
            end_time_seconds=end_time_seconds if end_time_seconds is not None else old.end_time_seconds,
        )
        await self._rpc.call(
            RPC_REORDER_SCENE_CLIPS,
            build_set_scene_clips_req(pid, scene.id, clips),
            source_path=f"/project/{pid}",
        )
        return await self._refresh_after_write(pid, scene.id)

    async def remove_scene_clip(
        self,
        project_id: str | None,
        scene_id: str,
        clip_index: int,
    ) -> Scene:
        pid = await self.resolve_project_id(project_id)
        scene = await self.get_scene(pid, scene_id)
        clips = list(scene.clips)
        if not (0 <= clip_index < len(clips)):
            raise ValidationError(f"Clip index {clip_index} out of range (0..{max(0, len(clips) - 1)}).")
        clips.pop(clip_index)
        await self._rpc.call(
            RPC_REORDER_SCENE_CLIPS,
            build_set_scene_clips_req(pid, scene.id, clips),
            source_path=f"/project/{pid}",
        )
        return await self._refresh_after_write(pid, scene.id)

    async def _start_scene_export(self, pid: str, request: list[Any]) -> Any:
        raw = await self._rpc.call(RPC_EXPORT_SCENE_START, request, source_path=f"/project/{pid}")
        handle = raw[1] if isinstance(raw, list) and len(raw) > 1 else None
        if not handle:
            raise GenerationError("Scene export did not return a job handle.")
        return handle

    async def _poll_scene_export(self, pid: str, handle: Any) -> tuple[Any, str | None]:
        raw = await self._rpc.call(
            RPC_EXPORT_SCENE_POLL, jspb_msg({1: handle}), source_path=f"/project/{pid}",
        )
        if not isinstance(raw, list) or not raw:
            return None, None
        candidate = raw[4] if len(raw) > 4 else None
        return raw[0], candidate if isinstance(candidate, str) else None

    async def export_scene_mp4(
        self,
        project_id: str | None,
        scene_id: str,
        *,
        output_path: str | Path | None = None,
        timeout: float = 180.0,
    ) -> tuple[str, Path | None]:
        """Render & stitch a Scene Builder timeline into a single MP4 via `GjQLTd` + `IxdSwd`.

        Returns ``(signed_mp4_url, saved_local_path_or_none)``.
        """
        pid = await self.resolve_project_id(project_id)
        scene = await self.get_scene(pid, scene_id)
        if not scene.clips:
            raise ValidationError(f"Scene {scene.id} ({scene.title!r}) has no clips to export.")

        job_handle = await self._start_scene_export(pid, build_export_scene_start_req(scene.clips))

        delays = poll_delays()
        deadline = time.monotonic() + timeout
        mp4_url: str | None = None
        while time.monotonic() < deadline:
            await asyncio.sleep(min(next(delays), max(0.0, deadline - time.monotonic())))
            state_code, candidate = await self._poll_scene_export(pid, job_handle)
            # Per `TOa` / `Mwb` (`js_5.js`), `f.wf()` (`_.Mu(this, 1)` -> `poll_raw[0]`) == 3 indicates done,
            # and `_.$y(f, 5)` -> `poll_raw[4]` carries the base64 MP4 bytes (or signed URL).
            if (state_code == 3 or state_code is None) and isinstance(candidate, str) and candidate:
                if candidate.startswith("http"):
                    mp4_url = candidate
                    break
                import base64

                mp4_bytes = base64.b64decode(candidate)
                dest = (
                    Path(output_path).expanduser()
                    if output_path
                    else (get_default_output_dir() / f"gflow_scene_{scene.id[:8]}.mp4")
                )
                if dest.is_dir():
                    dest = dest / f"gflow_scene_{scene.id[:8]}.mp4"
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(mp4_bytes)
                return f"file://{dest}", dest
            if state_code in (4, 5, 7):
                raise GenerationError(f"Scene MP4 export failed (state={state_code}).")

        if not mp4_url:
            raise GenerationError(f"Timed out after {timeout:.0f}s exporting scene {scene.id}.")

        saved_path: Path | None = None
        if output_path is not None:
            data, _ = await self._rpc.download_bytes(mp4_url)
            dest = Path(output_path).expanduser()
            if dest.is_dir():
                dest = dest / f"gflow_scene_{scene.id[:8]}.mp4"
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            saved_path = dest

        return mp4_url, saved_path
