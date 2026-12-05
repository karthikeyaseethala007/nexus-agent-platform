"""
Isolated Media, Video, Audio, Transcription, FFmpeg, HyperFrames, and 3D Coordinator
(Stage 3G.1: AI Media Generation Engine).

Control plane owns job creation, tenant authorization, approval gating,
fencing, asset metadata, and usage/cost attribution.
Isolated workers/adapters own heavy video/audio/FFmpeg/Whisper/HyperFrames execution.
"""

from __future__ import annotations

import asyncio
import importlib.util
import secrets
import shutil
import time
import uuid
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple


class MediaCapabilityType(str, Enum):
    VIDEO_RENDER = "video_render"
    SCRIPT_TO_VIDEO = "script_to_video"
    TEXT_TO_VIDEO = "text_to_video"
    IMAGE_TO_VIDEO = "image_to_video"
    VOICEOVER = "voiceover"
    TRANSCRIPTION = "transcription"
    AUDIO_PROCESS = "audio_process"
    MOTION_GRAPHICS = "motion_graphics"
    THREE_D_SCENE = "three_d_scene"


class MediaJobStatus(str, Enum):
    PENDING = "PENDING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    APPROVED = "APPROVED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    CANCELLED = "CANCELLED"


class MediaExecutionError(RuntimeError):
    """Raised when a media job cannot be dispatched or violates state guards."""


@dataclass(frozen=True)
class MediaJobSpec:
    job_id: str
    tenant_id: str
    agent_id: Optional[str]
    capability: MediaCapabilityType
    title: str
    prompt_or_script: str
    idempotency_key: str
    params: Dict[str, Any] = field(default_factory=dict)
    requires_approval: bool = True
    approved: bool = False
    estimated_cost_usd: float = 0.0
    actual_cost_usd: float = 0.0
    retry_count: int = 0
    max_retries: int = 1
    fencing_nonce: Optional[str] = None
    status: MediaJobStatus = MediaJobStatus.AWAITING_APPROVAL
    output_asset_id: Optional[str] = None
    error: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)


@dataclass(frozen=True)
class MediaAssetRecord:
    asset_id: str
    tenant_id: str
    job_id: str
    capability: MediaCapabilityType
    filename: str
    mime_type: str
    status: str
    project_id: Optional[str] = None
    size_bytes: int = 0
    metadata: Dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)


@dataclass(frozen=True)
class MediaProjectScene:
    scene_id: str
    narration_text: str
    duration_sec: float = 2.0
    visual_asset_path: Optional[str] = None
    caption_text: str = ""


@dataclass(frozen=True)
class MediaProjectSpec:
    project_id: str
    tenant_id: str
    title: str
    script_text: str
    workflow_type: str = "script_voiceover_visual"
    scenes: Tuple[MediaProjectScene, ...] = ()
    voiceover_path: Optional[str] = None
    background_audio_path: Optional[str] = None
    output_filename: str = "final_render.mp4"
    status: str = "DRAFT"
    version: int = 1
    render_job_id: Optional[str] = None
    final_asset_id: Optional[str] = None
    thumbnail_filename: Optional[str] = None
    created_at: float = field(default_factory=time.time)


def split_script_into_scenes(
    script_text: str,
    *,
    default_scene_duration: float = 2.0,
) -> Tuple[MediaProjectScene, ...]:
    """Splits a structured script (blank-line or sentence-delimited) into scenes."""
    raw = (script_text or "").strip()
    if not raw:
        return ()
    blocks = [b.strip() for b in raw.split("\n\n") if b.strip()]
    if len(blocks) == 1:
        blocks = [line.strip() for line in raw.splitlines() if line.strip()]
    scenes: List[MediaProjectScene] = []
    for idx, text in enumerate(blocks, start=1):
        scenes.append(
            MediaProjectScene(
                scene_id=f"scene_{idx}",
                narration_text=text,
                duration_sec=float(default_scene_duration),
                caption_text=text,
            )
        )
    return tuple(scenes)


MediaWorkerExecutor = Callable[[MediaJobSpec], Awaitable[Dict[str, Any]]]


def probe_media_capabilities(
    *,
    video_providers: Optional[List[Dict[str, Any]]] = None,
    audio_providers: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Honest runtime capability probe (never fabricates operational worker status).
    """
    ffmpeg_path = shutil.which("ffmpeg")
    whisper_installed = importlib.util.find_spec("whisper") is not None
    has_video_worker = bool(video_providers)
    has_audio_worker = bool(audio_providers)
    return {
        "isolated_execution_required": True,
        "ffmpeg_binary_present": bool(ffmpeg_path),
        "whisper_python_present": bool(whisper_installed),
        "external_video_worker_configured": has_video_worker,
        "external_tts_worker_configured": has_audio_worker,
        "three_d_viewer_available": True,
        "video_providers": list(video_providers or []),
        "audio_providers": list(audio_providers or []),
        "capabilities": {
            MediaCapabilityType.TEXT_TO_VIDEO.value: {
                "available": has_video_worker,
                "reason": "Video provider adapter configured" if has_video_worker else "Requires isolated video render worker",
            },
            MediaCapabilityType.IMAGE_TO_VIDEO.value: {
                "available": has_video_worker,
                "reason": "Video provider adapter configured" if has_video_worker else "Requires isolated video render worker",
            },
            MediaCapabilityType.SCRIPT_TO_VIDEO.value: {
                "available": has_video_worker,
                "reason": "Video provider adapter configured" if has_video_worker else "Requires isolated video render worker",
            },
            MediaCapabilityType.VIDEO_RENDER.value: {
                "available": has_video_worker,
                "reason": "Video provider adapter configured" if has_video_worker else "Requires isolated video render worker",
            },
            MediaCapabilityType.VOICEOVER.value: {
                "available": has_audio_worker,
                "reason": "Audio/TTS adapter configured" if has_audio_worker else "Requires authorized TTS provider/worker",
            },
            MediaCapabilityType.TRANSCRIPTION.value: {
                "available": bool(whisper_installed),
                "reason": "Local whisper module available" if whisper_installed else "Whisper package not installed",
            },
            MediaCapabilityType.AUDIO_PROCESS.value: {
                "available": bool(ffmpeg_path),
                "reason": "FFmpeg binary detected (worker-isolated)" if ffmpeg_path else "FFmpeg binary not found",
            },
            MediaCapabilityType.MOTION_GRAPHICS.value: {
                "available": False,
                "reason": "Requires isolated HyperFrames/render worker",
            },
            MediaCapabilityType.THREE_D_SCENE.value: {
                "available": True,
                "reason": "Client-side preview spec supported",
            },
        },
    }


class IsolatedMediaCoordinator:
    """
    Durable, tenant-scoped media job & asset coordinator.
    Enforces idempotency, human approval, execution fencing, UNKNOWN no-redispatch,
    output validation before asset registration, and usage/cost attribution.
    """

    def __init__(
        self,
        *,
        model_repo: Optional[Any] = None,
        approval_cost_threshold_usd: float = 0.05,
        provider_router: Optional[Any] = None,
    ) -> None:
        self._model_repo = model_repo
        self._approval_cost_threshold_usd = float(approval_cost_threshold_usd)
        self.provider_router = provider_router
        self._jobs: Dict[Tuple[str, str], MediaJobSpec] = {}
        self._idempotency_index: Dict[Tuple[str, str], str] = {}
        self._assets: Dict[Tuple[str, str], MediaAssetRecord] = {}
        self._projects: Dict[Tuple[str, str], MediaProjectSpec] = {}
        self._provider_gen_cache: Dict[Tuple[str, str], Dict[str, Any]] = {}

    def create_project(
        self,
        *,
        tenant_id: str,
        title: str,
        script_text: str,
        workflow_type: str = "script_voiceover_visual",
        scene_assets: Optional[List[str]] = None,
        scene_durations: Optional[List[float]] = None,
        voiceover_path: Optional[str] = None,
        background_audio_path: Optional[str] = None,
        output_filename: str = "final_render.mp4",
    ) -> MediaProjectSpec:
        clean_tenant = (tenant_id or "").strip()
        clean_title = (title or "").strip()[:128]
        if not clean_tenant or not clean_title:
            raise ValueError("tenant_id and title are required.")
        parsed = list(split_script_into_scenes(script_text))
        if not parsed:
            raise ValueError("script_text must produce at least one scene.")
        assets_list = list(scene_assets or [])
        durations_list = list(scene_durations or [])
        bound_scenes: List[MediaProjectScene] = []
        for idx, sc in enumerate(parsed):
            vis = assets_list[idx] if idx < len(assets_list) else (assets_list[-1] if assets_list else None)
            dur = float(durations_list[idx]) if idx < len(durations_list) else sc.duration_sec
            bound_scenes.append(replace(sc, visual_asset_path=vis, duration_sec=dur))

        proj_id = f"mproj_{uuid.uuid4().hex[:12]}"
        proj = MediaProjectSpec(
            project_id=proj_id,
            tenant_id=clean_tenant,
            title=clean_title,
            script_text=script_text,
            workflow_type=workflow_type,
            scenes=tuple(bound_scenes),
            voiceover_path=voiceover_path,
            background_audio_path=background_audio_path,
            output_filename=output_filename,
        )
        self._projects[(clean_tenant, proj_id)] = proj
        return proj

    def get_project(self, *, tenant_id: str, project_id: str) -> Optional[MediaProjectSpec]:
        return self._projects.get((tenant_id.strip(), project_id.strip()))

    def list_projects(self, *, tenant_id: str) -> List[MediaProjectSpec]:
        t = (tenant_id or "").strip()
        return sorted(
            [p for (pt, _), p in self._projects.items() if pt == t],
            key=lambda p: p.created_at,
            reverse=True,
        )

    def update_project(
        self,
        *,
        tenant_id: str,
        project_id: str,
        title: Optional[str] = None,
        scenes: Optional[List[Dict[str, Any]]] = None,
        voiceover_path: Optional[str] = None,
        background_audio_path: Optional[str] = None,
        expected_version: Optional[int] = None,
    ) -> MediaProjectSpec:
        proj = self.get_project(tenant_id=tenant_id, project_id=project_id)
        if proj is None:
            raise KeyError(f"Media project '{project_id}' not found for tenant '{tenant_id}'.")
        if expected_version is not None and int(proj.version) != int(expected_version):
            raise MediaExecutionError(
                f"Optimistic concurrency conflict for project '{project_id}': "
                f"expected version {expected_version}, actual {proj.version}."
            )
        new_scenes = proj.scenes
        if scenes is not None:
            parsed: List[MediaProjectScene] = []
            for idx, raw_s in enumerate(scenes, start=1):
                dur = float(raw_s.get("duration_sec") or 2.0)
                if dur <= 0:
                    raise ValueError("Scene duration_sec must be positive.")
                nar = str(raw_s.get("narration_text") or "").strip()
                if not nar:
                    raise ValueError("Scene narration_text is required.")
                parsed.append(
                    MediaProjectScene(
                        scene_id=str(raw_s.get("scene_id") or f"scene_{idx}"),
                        narration_text=nar,
                        duration_sec=dur,
                        visual_asset_path=raw_s.get("visual_asset_path"),
                        caption_text=str(raw_s.get("caption_text") or nar),
                    )
                )
            new_scenes = tuple(parsed)

        updated = replace(
            proj,
            title=(title.strip()[:128] if title is not None else proj.title),
            scenes=new_scenes,
            voiceover_path=voiceover_path if voiceover_path is not None else proj.voiceover_path,
            background_audio_path=background_audio_path if background_audio_path is not None else proj.background_audio_path,
            version=proj.version + 1,
        )
        self._projects[(tenant_id.strip(), project_id.strip())] = updated
        return updated

    def estimate_project_cost(
        self,
        *,
        tenant_id: str,
        project_id: str,
        visual_kind: str = "image",
        visual_provider_id: Optional[str] = None,
        generate_voiceover: bool = False,
        audio_provider_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        proj = self.get_project(tenant_id=tenant_id, project_id=project_id)
        if proj is None:
            raise KeyError(f"Media project '{project_id}' not found for tenant '{tenant_id}'.")
        missing_scenes = [s.scene_id for s in proj.scenes if not (s.visual_asset_path or "").strip()]
        need_vo = bool(generate_voiceover and not (proj.voiceover_path or "").strip())
        vis_cost = 0.0
        aud_cost = 0.0
        if self.provider_router is not None:
            if missing_scenes:
                try:
                    ve = self.provider_router.select_provider(tenant_id=tenant_id, kind=visual_kind, provider_id=visual_provider_id)
                    vis_cost = len(missing_scenes) * float(ve.estimated_unit_cost_usd)
                except Exception:
                    pass
            if need_vo:
                try:
                    ae = self.provider_router.select_provider(tenant_id=tenant_id, kind="audio", provider_id=audio_provider_id)
                    aud_cost = float(ae.estimated_unit_cost_usd)
                except Exception:
                    pass
        total = round(vis_cost + aud_cost, 6)
        return {
            "project_id": project_id,
            "missing_scenes": missing_scenes,
            "need_voiceover": need_vo,
            "estimated_cost_usd": total,
            "requires_approval": total >= self._approval_cost_threshold_usd,
        }

    def submit_project_render(
        self,
        *,
        tenant_id: str,
        project_id: str,
        agent_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        approved: bool = False,
    ) -> MediaJobSpec:
        proj = self.get_project(tenant_id=tenant_id, project_id=project_id)
        if proj is None:
            raise KeyError(f"Media project '{project_id}' not found for tenant '{tenant_id}'.")
        job = self.submit_job(
            tenant_id=tenant_id,
            agent_id=agent_id,
            capability=MediaCapabilityType.SCRIPT_TO_VIDEO.value,
            title=f"Render: {proj.title}",
            prompt_or_script=proj.script_text,
            idempotency_key=idempotency_key or f"proj:{project_id}",
            params={
                "project_id": proj.project_id,
                "workflow_type": proj.workflow_type,
                "output_path": proj.output_filename,
                "voiceover_path": proj.voiceover_path,
                "background_audio_path": proj.background_audio_path,
                "scenes": [
                    {
                        "scene_id": s.scene_id,
                        "duration_sec": s.duration_sec,
                        "visual_prompt": s.narration_text,
                        "caption_text": s.caption_text,
                        "visual_asset_path": s.visual_asset_path,
                    }
                    for s in proj.scenes
                ],
            },
            approved=approved,
        )
        self._projects[(tenant_id.strip(), project_id.strip())] = replace(
            proj, status="RENDER_QUEUED", render_job_id=job.job_id
        )
        return job

    async def prepare_project_assets(
        self,
        *,
        tenant_id: str,
        project_id: str,
        visual_kind: str = "image",  # image | video
        visual_provider_id: Optional[str] = None,
        generate_voiceover: bool = False,
        audio_provider_id: Optional[str] = None,
        voice: str = "neutral",
        language: str = "en",
        max_cost_usd: float = 1.0,
        approved: bool = False,
    ) -> MediaProjectSpec:
        """
        Identifies missing scene visuals and optional voiceover on a MediaProjectSpec,
        enforces cost/approval/idempotency/UNKNOWN controls, invokes configured
        provider adapters, validates outputs, and binds assets to the project.
        """
        from .media_adapters import AudioGenerationRequest, VideoGenerationRequest, validate_video_request
        from .media_providers import ImageGenerationRequest, validate_image_request

        proj = self.get_project(tenant_id=tenant_id, project_id=project_id)
        if proj is None:
            raise KeyError(f"Media project '{project_id}' not found for tenant '{tenant_id}'.")
        if self.provider_router is None:
            raise MediaExecutionError("No MediaProviderRouter configured for asset generation.")

        missing_indices = [i for i, s in enumerate(proj.scenes) if not (s.visual_asset_path or "").strip()]
        need_vo = bool(generate_voiceover and not (proj.voiceover_path or "").strip())
        if not missing_indices and not need_vo:
            return proj

        vis_entry = None
        if missing_indices:
            vis_entry = self.provider_router.select_provider(
                tenant_id=tenant_id,
                kind=visual_kind,
                provider_id=visual_provider_id,
                max_cost_usd=max_cost_usd,
            )
        aud_entry = None
        if need_vo:
            aud_entry = self.provider_router.select_provider(
                tenant_id=tenant_id,
                kind="audio",
                provider_id=audio_provider_id,
                max_cost_usd=max_cost_usd,
            )

        est_cost = (
            (len(missing_indices) * vis_entry.estimated_unit_cost_usd if vis_entry else 0.0)
            + (aud_entry.estimated_unit_cost_usd if aud_entry else 0.0)
        )
        if est_cost > max_cost_usd:
            raise MediaExecutionError(
                f"Estimated generation cost ${est_cost:.4f} exceeds max_cost_usd=${max_cost_usd:.4f}."
            )
        if est_cost >= self._approval_cost_threshold_usd and not approved:
            raise PermissionError(
                f"Human approval required for paid generation (estimated cost ${est_cost:.4f})."
            )

        updated_scenes = list(proj.scenes)
        for idx in missing_indices:
            sc = updated_scenes[idx]
            idem = f"gen:{project_id}:{sc.scene_id}:{visual_kind}"
            cached = self._provider_gen_cache.get((tenant_id, idem))
            if cached is not None:
                if cached.get("status") == "UNKNOWN":
                    raise MediaExecutionError(f"Generation '{idem}' is UNKNOWN; automatic retry blocked.")
                updated_scenes[idx] = replace(sc, visual_asset_path=cached["output_path"])
                continue

            try:
                if visual_kind == "image":
                    req = ImageGenerationRequest(prompt=sc.narration_text)
                    validate_image_request(vis_entry.adapter.capabilities, req)
                    res = await vis_entry.adapter.generate_image(req)
                    cap_type = MediaCapabilityType.IMAGE_TO_VIDEO
                    mime = res.mime_type
                else:
                    req_v = VideoGenerationRequest(mode="text_to_video", prompt_or_script=sc.narration_text, duration_sec=sc.duration_sec)
                    validate_video_request(vis_entry.adapter.capabilities, req_v)
                    res = await vis_entry.adapter.submit_video_job(req_v)
                    cap_type = MediaCapabilityType.TEXT_TO_VIDEO
                    mime = res.mime_type
            except TimeoutError as exc:
                self._provider_gen_cache[(tenant_id, idem)] = {"status": "UNKNOWN", "error": str(exc)}
                raise MediaExecutionError(f"Ambiguous provider timeout for '{idem}': {exc}") from exc

            if res.status == "UNKNOWN":
                self._provider_gen_cache[(tenant_id, idem)] = {"status": "UNKNOWN"}
                raise MediaExecutionError(f"Provider returned UNKNOWN for '{idem}'; automatic retry blocked.")
            if res.status != "COMPLETED" or not (res.output_path or "").strip():
                raise MediaExecutionError(f"Provider generation failed for '{sc.scene_id}': {res.error or res.status}")

            asset_id = f"masset_{uuid.uuid4().hex[:12]}"
            self._assets[(tenant_id, asset_id)] = MediaAssetRecord(
                asset_id=asset_id,
                tenant_id=tenant_id,
                job_id=idem,
                capability=cap_type,
                filename=Path(res.output_path).name,
                mime_type=mime,
                status="READY",
                metadata={"provider_id": vis_entry.provider_id, "cost_usd": res.cost_usd},
            )
            self._provider_gen_cache[(tenant_id, idem)] = {"status": "COMPLETED", "output_path": res.output_path, "asset_id": asset_id}
            if self._model_repo is not None and hasattr(self._model_repo, "record_usage_event") and res.cost_usd > 0:
                self._model_repo.record_usage_event(
                    tenant_id=tenant_id,
                    agent_id="media-provider",
                    model_id=vis_entry.model_id or vis_entry.provider_id,
                    tokens_used=0,
                    cost_usd=res.cost_usd,
                )
            updated_scenes[idx] = replace(sc, visual_asset_path=res.output_path)

        new_vo_path = proj.voiceover_path
        if need_vo and aud_entry is not None:
            vo_idem = f"gen:{project_id}:voiceover"
            cached_vo = self._provider_gen_cache.get((tenant_id, vo_idem))
            if cached_vo is not None:
                if cached_vo.get("status") == "UNKNOWN":
                    raise MediaExecutionError("Voiceover generation is UNKNOWN; automatic retry blocked.")
                new_vo_path = cached_vo["output_path"]
            else:
                full_script = " ".join(s.narration_text for s in updated_scenes)
                ares = await aud_entry.adapter.synthesize(
                    AudioGenerationRequest(text=full_script, voice=voice, language=language)
                )
                if ares.status == "UNKNOWN":
                    self._provider_gen_cache[(tenant_id, vo_idem)] = {"status": "UNKNOWN"}
                    raise MediaExecutionError("Voiceover provider returned UNKNOWN.")
                if ares.status != "COMPLETED" or not (ares.output_path or "").strip():
                    raise MediaExecutionError(f"Voiceover generation failed: {ares.error or ares.status}")
                vo_asset_id = f"masset_{uuid.uuid4().hex[:12]}"
                self._assets[(tenant_id, vo_asset_id)] = MediaAssetRecord(
                    asset_id=vo_asset_id,
                    tenant_id=tenant_id,
                    job_id=vo_idem,
                    capability=MediaCapabilityType.VOICEOVER,
                    filename=Path(ares.output_path).name,
                    mime_type=ares.mime_type,
                    status="READY",
                    metadata={"provider_id": aud_entry.provider_id, "cost_usd": ares.cost_usd},
                )
                self._provider_gen_cache[(tenant_id, vo_idem)] = {"status": "COMPLETED", "output_path": ares.output_path}
                new_vo_path = ares.output_path

        updated_proj = replace(proj, scenes=tuple(updated_scenes), voiceover_path=new_vo_path, status="ASSETS_READY")
        self._projects[(tenant_id.strip(), project_id.strip())] = updated_proj
        return updated_proj

    def _has_durable_repo(self) -> bool:
        return (
            self._model_repo is not None
            and hasattr(self._model_repo, "register_tool_execution")
            and hasattr(self._model_repo, "start_tool_execution_fenced")
            and hasattr(self._model_repo, "commit_tool_execution")
        )

    def submit_job(
        self,
        *,
        tenant_id: str,
        capability: str,
        title: str,
        prompt_or_script: str,
        agent_id: Optional[str] = None,
        params: Optional[Dict[str, Any]] = None,
        idempotency_key: Optional[str] = None,
        estimated_cost_usd: float = 0.0,
        requires_approval: Optional[bool] = None,
        approved: bool = False,
        max_retries: int = 1,
    ) -> MediaJobSpec:
        clean_tenant = (tenant_id or "").strip()
        if not clean_tenant:
            raise ValueError("Authenticated tenant_id is required.")
        cap = MediaCapabilityType(capability)
        clean_title = (title or "").strip()[:128]
        clean_prompt = (prompt_or_script or "").strip()[:16384]
        if not clean_title or not clean_prompt:
            raise ValueError("title and prompt_or_script are required.")

        idem = (idempotency_key or "").strip() or f"auto-{uuid.uuid4().hex[:12]}"
        existing_id = self._idempotency_index.get((clean_tenant, idem))
        if existing_id is not None:
            existing = self._jobs[(clean_tenant, existing_id)]
            if existing.status == MediaJobStatus.UNKNOWN:
                raise MediaExecutionError(
                    f"Media job '{existing_id}' is UNKNOWN; duplicate dispatch blocked."
                )
            return existing

        # High-cost or sensitive media operations require approval by default
        needs_approval = (
            True
            if requires_approval is None
            else (bool(requires_approval) or float(estimated_cost_usd) >= self._approval_cost_threshold_usd)
        )
        if needs_approval and not approved:
            status = MediaJobStatus.AWAITING_APPROVAL
        elif approved:
            status = MediaJobStatus.APPROVED
        else:
            status = MediaJobStatus.PENDING

        job_id = f"mjob_{uuid.uuid4().hex[:12]}"
        spec = MediaJobSpec(
            job_id=job_id,
            tenant_id=clean_tenant,
            agent_id=(agent_id or "").strip() or None,
            capability=cap,
            title=clean_title,
            prompt_or_script=clean_prompt,
            idempotency_key=idem,
            params=dict(params or {}),
            requires_approval=needs_approval,
            approved=bool(approved),
            estimated_cost_usd=max(0.0, float(estimated_cost_usd)),
            max_retries=max(0, min(int(max_retries), 3)),
            status=status,
        )
        if self._model_repo is not None and hasattr(self._model_repo, "register_tool_execution"):
            self._model_repo.register_tool_execution(
                clean_tenant,
                job_id,
                f"media.{cap.value}",
                {"title": clean_title, "capability": cap.value, "idempotency_key": idem},
                requires_human_approval=(status == MediaJobStatus.AWAITING_APPROVAL),
                agent_id=spec.agent_id,
            )
        self._jobs[(clean_tenant, job_id)] = spec
        self._idempotency_index[(clean_tenant, idem)] = job_id
        return spec

    def approve_job(self, *, tenant_id: str, job_id: str) -> MediaJobSpec:
        spec = self._jobs.get((tenant_id, job_id))
        if spec is None:
            raise KeyError(f"Media job '{job_id}' not found for tenant '{tenant_id}'.")
        if spec.status == MediaJobStatus.UNKNOWN:
            raise MediaExecutionError(f"Cannot approve media job '{job_id}' in UNKNOWN state.")
        if spec.status in (MediaJobStatus.CANCELLED, MediaJobStatus.COMPLETED):
            raise MediaExecutionError(f"Cannot approve media job '{job_id}' in terminal state '{spec.status.value}'.")
        updated = replace(spec, approved=True, status=MediaJobStatus.APPROVED, updated_at=time.time())
        self._jobs[(tenant_id, job_id)] = updated
        return updated

    def cancel_job(self, *, tenant_id: str, job_id: str) -> MediaJobSpec:
        spec = self._jobs.get((tenant_id, job_id))
        if spec is None:
            raise KeyError(f"Media job '{job_id}' not found for tenant '{tenant_id}'.")
        if spec.status in (MediaJobStatus.COMPLETED, MediaJobStatus.UNKNOWN):
            raise MediaExecutionError(f"Cannot cancel media job '{job_id}' in state '{spec.status.value}'.")
        updated = replace(spec, status=MediaJobStatus.CANCELLED, updated_at=time.time())
        self._jobs[(tenant_id, job_id)] = updated
        return updated

    async def execute_job(
        self,
        *,
        tenant_id: str,
        job_id: str,
        worker: MediaWorkerExecutor,
        timeout_seconds: float = 30.0,
    ) -> MediaJobSpec:
        spec = self._jobs.get((tenant_id, job_id))
        if spec is None:
            raise KeyError(f"Media job '{job_id}' not found for tenant '{tenant_id}'.")
        if spec.status == MediaJobStatus.UNKNOWN:
            raise MediaExecutionError(f"Media job '{job_id}' is UNKNOWN; manual reconciliation required.")
        if spec.status == MediaJobStatus.CANCELLED:
            raise MediaExecutionError(f"Media job '{job_id}' is CANCELLED.")
        if spec.status == MediaJobStatus.COMPLETED:
            return spec
        if spec.requires_approval and not spec.approved:
            raise PermissionError(f"Media job '{job_id}' requires human approval before execution.")
        if spec.status == MediaJobStatus.FAILED and spec.retry_count >= spec.max_retries:
            raise MediaExecutionError(f"Media job '{job_id}' exhausted max_retries ({spec.max_retries}).")

        nonce = (
            self._model_repo.start_tool_execution_fenced(tenant_id, job_id)
            if self._has_durable_repo()
            else secrets.token_hex(8)
        )
        attempt_retry = spec.retry_count + (1 if spec.status == MediaJobStatus.FAILED else 0)
        running = replace(
            spec,
            status=MediaJobStatus.RUNNING,
            fencing_nonce=nonce,
            retry_count=attempt_retry,
            updated_at=time.time(),
        )
        self._jobs[(tenant_id, job_id)] = running

        try:
            result = await asyncio.wait_for(worker(running), timeout=max(0.05, float(timeout_seconds)))
        except asyncio.TimeoutError:
            err = f"timeout_unknown:{timeout_seconds}s"
            unk = replace(running, status=MediaJobStatus.UNKNOWN, error=err, updated_at=time.time())
            self._jobs[(tenant_id, job_id)] = unk
            if self._has_durable_repo() and hasattr(self._model_repo, "fail_tool_execution"):
                self._model_repo.fail_tool_execution(
                    tenant_id, job_id, err, is_ambiguous=True, expected_nonce=nonce
                )
            return unk
        except Exception as exc:
            err = str(exc)
            failed = replace(running, status=MediaJobStatus.FAILED, error=err, updated_at=time.time())
            self._jobs[(tenant_id, job_id)] = failed
            if self._has_durable_repo() and hasattr(self._model_repo, "fail_tool_execution"):
                self._model_repo.fail_tool_execution(
                    tenant_id, job_id, err, is_ambiguous=False, expected_nonce=nonce
                )
            return failed

        # Validate output metadata before registering asset
        filename = str((result or {}).get("filename") or "").strip()
        mime_type = str((result or {}).get("mime_type") or "").strip()
        if not filename or not mime_type:
            err = "Worker output validation failed: filename and mime_type are required."
            failed = replace(running, status=MediaJobStatus.FAILED, error=err, updated_at=time.time())
            self._jobs[(tenant_id, job_id)] = failed
            return failed

        cost_usd = float((result or {}).get("cost_usd") or 0.0)
        asset_id = f"masset_{uuid.uuid4().hex[:12]}"
        asset = MediaAssetRecord(
            asset_id=asset_id,
            tenant_id=tenant_id,
            job_id=job_id,
            capability=running.capability,
            filename=filename,
            mime_type=mime_type,
            status="READY",
            project_id=running.params.get("project_id"),
            size_bytes=int((result or {}).get("size_bytes") or 0),
            metadata=dict((result or {}).get("metadata") or {}),
        )
        self._assets[(tenant_id, asset_id)] = asset

        completed = replace(
            running,
            status=MediaJobStatus.COMPLETED,
            output_asset_id=asset_id,
            actual_cost_usd=cost_usd,
            error=None,
            updated_at=time.time(),
        )
        self._jobs[(tenant_id, job_id)] = completed

        if self._has_durable_repo():
            self._model_repo.commit_tool_execution(
                tenant_id,
                job_id,
                {"asset_id": asset_id, "filename": filename, "mime_type": mime_type, "cost_usd": cost_usd},
                expected_nonce=nonce,
            )
        if self._model_repo is not None and hasattr(self._model_repo, "record_usage_event") and cost_usd > 0:
            self._model_repo.record_usage_event(
                tenant_id=tenant_id,
                agent_id=running.agent_id or "media-worker",
                model_id=f"media.{running.capability.value}",
                tokens_used=0,
                cost_usd=cost_usd,
            )
        return completed

    def get_job(self, *, tenant_id: str, job_id: str) -> Optional[MediaJobSpec]:
        return self._jobs.get((tenant_id.strip(), job_id.strip()))

    def list_jobs(self, *, tenant_id: str) -> List[MediaJobSpec]:
        clean_tenant = (tenant_id or "").strip()
        return sorted(
            [j for (t, _), j in self._jobs.items() if t == clean_tenant],
            key=lambda j: j.created_at,
            reverse=True,
        )

    def list_assets(self, *, tenant_id: str) -> List[MediaAssetRecord]:
        clean_tenant = (tenant_id or "").strip()
        return sorted(
            [a for (t, _), a in self._assets.items() if t == clean_tenant],
            key=lambda a: a.created_at,
            reverse=True,
        )

    def get_asset(self, *, tenant_id: str, asset_id: str) -> Optional[MediaAssetRecord]:
        return self._assets.get((tenant_id.strip(), asset_id.strip()))

    def search_assets(
        self,
        *,
        tenant_id: str,
        query: str = "",
        project_id: Optional[str] = None,
        capability: Optional[str] = None,
    ) -> List[MediaAssetRecord]:
        q = (query or "").strip().lower()
        pid = (project_id or "").strip() or None
        cap = (capability or "").strip().lower() or None
        out: List[MediaAssetRecord] = []
        for asset in self.list_assets(tenant_id=tenant_id):
            if pid and asset.project_id != pid:
                continue
            if cap and asset.capability.value != cap:
                continue
            if q and q not in f"{asset.asset_id} {asset.filename} {asset.mime_type}".lower():
                continue
            out.append(asset)
        return out
