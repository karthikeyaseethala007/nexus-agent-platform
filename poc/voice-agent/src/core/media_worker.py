"""
Isolated Media Worker Process & Entry Point (Stage 3G.2).

Independently executable (`python -m src.core.media_worker`) and strictly
separate from the Nexus FastAPI control-plane process. Claims eligible
(`PENDING` or `APPROVED`) media jobs, executes bounded FFmpeg operations
via argument arrays inside `AgentWorkspace`, validates outputs via `ffprobe`,
and registers assets through `IsolatedMediaCoordinator`.
"""

from __future__ import annotations

import argparse
import asyncio
import mimetypes
import signal
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from .agent_workspace import AgentWorkspace
from .media_adapters import (
    FFmpegProcessor,
    FFmpegValidationError,
    HyperFramesCompositionSpec,
    HyperFramesFFmpegRenderer,
    HyperFramesScene,
    SubprocessFFmpegRunner,
    probe_media_metadata,
)
from .media_workspace import (
    IsolatedMediaCoordinator,
    MediaCapabilityType,
    MediaJobSpec,
    MediaJobStatus,
)


class IsolatedMediaWorker:
    """
    Bounded, tenant-isolated media worker.
    Never claims `AWAITING_APPROVAL`, `UNKNOWN`, `CANCELLED`, or `COMPLETED` jobs.
    """

    def __init__(
        self,
        *,
        coordinator: IsolatedMediaCoordinator,
        workspace_base_root: str | Path,
        max_concurrency: int = 2,
        timeout_seconds: float = 60.0,
        max_input_bytes: int = 250 * 1024 * 1024,
        max_output_bytes: int = 250 * 1024 * 1024,
        max_duration_sec: float = 600.0,
    ) -> None:
        self.coordinator = coordinator
        self.workspace_base_root = Path(workspace_base_root).resolve()
        self.max_concurrency = max(1, int(max_concurrency))
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self.max_input_bytes = int(max_input_bytes)
        self.max_output_bytes = int(max_output_bytes)
        self.max_duration_sec = float(max_duration_sec)
        self._semaphore = asyncio.Semaphore(self.max_concurrency)
        self._runner = SubprocessFFmpegRunner()
        self._stop_requested = False
        self.worker_id = f"mworker_{uuid.uuid4().hex[:8]}"
        self.active_jobs = 0
        self.last_heartbeat_at = time.time()
        self.last_success_at: Optional[float] = None
        self.last_error: Optional[str] = None
        self.last_duration_ms: Optional[float] = None

    def heartbeat(self) -> float:
        self.last_heartbeat_at = time.time()
        return self.last_heartbeat_at

    def is_stale(self, *, stale_after_sec: float = 60.0) -> bool:
        return (time.time() - self.last_heartbeat_at) > float(stale_after_sec)

    def status_snapshot(self, *, stale_after_sec: float = 60.0) -> Dict[str, Any]:
        stale = self.is_stale(stale_after_sec=stale_after_sec)
        return {
            "worker_id": self.worker_id,
            "available": not self._stop_requested and not stale,
            "stale": stale,
            "active_jobs": self.active_jobs,
            "concurrency_limit": self.max_concurrency,
            "last_heartbeat_at": self.last_heartbeat_at,
            "last_success_at": self.last_success_at,
            "last_duration_ms": self.last_duration_ms,
            "last_error": self.last_error,
        }

    def request_stop(self) -> None:
        self._stop_requested = True

    def claim_eligible_jobs(self, *, tenant_id: str) -> List[MediaJobSpec]:
        """Returns only PENDING or APPROVED jobs for the tenant (never UNKNOWN/AWAITING_APPROVAL)."""
        return [
            j
            for j in self.coordinator.list_jobs(tenant_id=tenant_id)
            if j.status in (MediaJobStatus.PENDING, MediaJobStatus.APPROVED)
            and (not j.requires_approval or j.approved)
        ]

    async def process_job(self, spec: MediaJobSpec) -> MediaJobSpec:
        """Executes a single claimed media job inside a tenant/agent-contained workspace."""
        async with self._semaphore:
            self.active_jobs += 1
            self.heartbeat()
            t0 = time.monotonic()
            try:
                res = await self.coordinator.execute_job(
                    tenant_id=spec.tenant_id,
                    job_id=spec.job_id,
                    worker=self._run_worker_task,
                    timeout_seconds=self.timeout_seconds,
                )
                self.last_duration_ms = round((time.monotonic() - t0) * 1000.0, 2)
                if res.status == MediaJobStatus.COMPLETED:
                    self.last_success_at = time.time()
                elif res.error:
                    self.last_error = res.error
                self.heartbeat()
                return res
            except Exception as exc:
                self.last_error = str(exc)
                self.last_duration_ms = round((time.monotonic() - t0) * 1000.0, 2)
                raise
            finally:
                self.active_jobs = max(0, self.active_jobs - 1)

    async def run_once(self, *, tenant_id: str) -> List[MediaJobSpec]:
        """Claims and processes all currently eligible jobs for `tenant_id`."""
        eligible = self.claim_eligible_jobs(tenant_id=tenant_id)
        if not eligible or self._stop_requested:
            return []
        tasks = [self.process_job(job) for job in eligible]
        return list(await asyncio.gather(*tasks, return_exceptions=False))

    async def _run_worker_task(self, spec: MediaJobSpec) -> Dict[str, Any]:
        if spec.capability not in (
            MediaCapabilityType.AUDIO_PROCESS,
            MediaCapabilityType.VIDEO_RENDER,
            MediaCapabilityType.SCRIPT_TO_VIDEO,
            MediaCapabilityType.MOTION_GRAPHICS,
        ):
            raise RuntimeError(
                f"Local FFmpeg worker does not execute '{spec.capability.value}' without an external provider."
            )

        agent_scope = (spec.agent_id or "media-worker").strip() or "media-worker"
        ws = AgentWorkspace(
            base_root=self.workspace_base_root,
            tenant_id=spec.tenant_id,
            agent_id=agent_scope,
        )
        ws.ensure_root()

        processor = FFmpegProcessor(
            workspace=ws,
            runner=self._runner,
            timeout_seconds=self.timeout_seconds,
            max_input_bytes=self.max_input_bytes,
            max_output_bytes=self.max_output_bytes,
            max_duration_sec=self.max_duration_sec,
        )

        params = dict(spec.params or {})
        if spec.capability in (MediaCapabilityType.SCRIPT_TO_VIDEO, MediaCapabilityType.MOTION_GRAPHICS):
            raw_scenes = params.get("scenes") or []
            hf_scenes = tuple(
                HyperFramesScene(
                    scene_id=str(s.get("scene_id") or f"s{i}"),
                    duration_sec=float(s.get("duration_sec") or 2.0),
                    visual_prompt=str(s.get("visual_prompt") or ""),
                    caption_text=str(s.get("caption_text") or ""),
                    visual_asset_path=s.get("visual_asset_path"),
                )
                for i, s in enumerate(raw_scenes, start=1)
            )
            comp = HyperFramesCompositionSpec(
                workflow_type=str(params.get("workflow_type") or "script_voiceover_visual"),
                title=spec.title,
                scenes=hf_scenes,
                voiceover_path=params.get("voiceover_path"),
                background_audio_path=params.get("background_audio_path"),
            )
            output_path = str(params.get("output_path") or "final_render.mp4").strip()
            renderer = HyperFramesFFmpegRenderer(processor=processor, approved=spec.approved)
            res = await renderer.render(comp, output_path=output_path)
            out_file = Path(res.output_path or "")
            thumb_name = f"{out_file.stem}_thumb.png"
            await processor.execute(
                operation="thumbnail",
                input_paths=[output_path],
                output_path=thumb_name,
                params={"timestamp": "00:00:00"},
                approved=spec.approved,
            )
            meta = await probe_media_metadata(out_file)
            meta["thumbnail_filename"] = thumb_name
            return {
                "filename": out_file.name,
                "mime_type": "video/mp4",
                "size_bytes": int(out_file.stat().st_size),
                "cost_usd": 0.0,
                "metadata": meta,
            }

        operation = str(params.get("operation") or "convert").strip()
        input_paths = params.get("input_paths") or []
        output_path = str(params.get("output_path") or "").strip()
        if not isinstance(input_paths, list) or not input_paths or not output_path:
            raise FFmpegValidationError("Media job params require non-empty 'input_paths' list and 'output_path'.")

        out_file = await processor.execute(
            operation=operation,
            input_paths=[str(p) for p in input_paths],
            output_path=output_path,
            params=params.get("ffmpeg_params") or {},
            approved=spec.approved,
        )

        meta = await probe_media_metadata(out_file)
        if meta.get("probed") and float(meta.get("duration_sec") or 0.0) > self.max_duration_sec:
            raise FFmpegValidationError(
                f"Output duration {meta['duration_sec']}s exceeds max_duration_sec={self.max_duration_sec}s."
            )

        guessed_mime, _ = mimetypes.guess_type(out_file.name)
        return {
            "filename": out_file.name,
            "mime_type": guessed_mime or "application/octet-stream",
            "size_bytes": int(out_file.stat().st_size),
            "cost_usd": 0.0,
            "metadata": meta,
        }


async def _main_async(args: argparse.Namespace) -> int:
    coord = IsolatedMediaCoordinator()
    worker = IsolatedMediaWorker(
        coordinator=coord,
        workspace_base_root=args.workspace_root,
        max_concurrency=args.max_concurrency,
        timeout_seconds=args.timeout_seconds,
    )
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, worker.request_stop)
        except NotImplementedError:
            pass

    if args.once:
        await worker.run_once(tenant_id=args.tenant_id)
        return 0

    while not worker._stop_requested:
        await worker.run_once(tenant_id=args.tenant_id)
        await asyncio.sleep(args.poll_interval)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Nexus Isolated Media Worker")
    parser.add_argument("--workspace-root", default="/tmp/nexus_media_workspaces")
    parser.add_argument("--tenant-id", default="default")
    parser.add_argument("--max-concurrency", type=int, default=2)
    parser.add_argument("--timeout-seconds", type=float, default=60.0)
    parser.add_argument("--poll-interval", type=float, default=2.0)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
