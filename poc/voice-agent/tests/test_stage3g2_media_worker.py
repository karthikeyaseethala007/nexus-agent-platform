"""
Stage 3G.2 — Isolated Media Worker & Real FFmpeg Execution Tests.

Generates tiny synthetic media fixtures locally and executes real FFmpeg
operations via `IsolatedMediaWorker` + `SubprocessFFmpegRunner` + `ffprobe`.
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import pytest

from src.core.agent_workspace import AgentWorkspace
from src.core.media_worker import IsolatedMediaWorker
from src.core.media_workspace import (
    IsolatedMediaCoordinator,
    MediaExecutionError,
    MediaJobStatus,
)
from src.core.model_persistence import ConcurrentToolExecutionError


class _FencedRepo:
    def __init__(self, *, fail_commit: bool = False) -> None:
        self.executions: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.fail_commit = fail_commit

    def register_tool_execution(self, tenant_id: str, eid: str, tool_name: str, args: Dict[str, Any], **_kw: Any) -> bool:
        self.executions[(tenant_id, eid)] = {"status": "PENDING", "nonce": None}
        return True

    def start_tool_execution_fenced(self, tenant_id: str, eid: str) -> str:
        rec = self.executions[(tenant_id, eid)]
        if rec["status"] != "PENDING":
            raise ConcurrentToolExecutionError(f"Expected PENDING, got {rec['status']}.")
        rec["status"] = "EXECUTING"
        rec["nonce"] = "fence-abc"
        return "fence-abc"

    def commit_tool_execution(self, tenant_id: str, eid: str, result_payload: Dict[str, Any], expected_nonce: Optional[str] = None) -> None:
        if self.fail_commit:
            raise RuntimeError("repo_commit_failed")
        rec = self.executions[(tenant_id, eid)]
        if rec["status"] != "EXECUTING" or rec["nonce"] != expected_nonce:
            raise ConcurrentToolExecutionError("Stale fencing nonce.")
        rec["status"] = "COMMITTED"
        rec["result_payload"] = result_payload

    def fail_tool_execution(self, tenant_id: str, eid: str, error_details: str = "", is_ambiguous: bool = False, **_kw: Any) -> None:
        self.executions[(tenant_id, eid)]["status"] = "UNKNOWN" if is_ambiguous else "FAILED"


def _create_synthetic_mp4(target: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("FFmpeg binary not installed locally.")
    subprocess.run(
        [
            ffmpeg, "-y", "-nostdin",
            "-f", "lavfi", "-i", "testsrc=duration=1:size=160x120:rate=10",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
            str(target),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


@pytest.mark.asyncio
async def test_real_ffmpeg_worker_extract_trim_thumbnail_and_asset_registration(tmp_path: Path) -> None:
    ws = AgentWorkspace(base_root=tmp_path, tenant_id="tenant-a", agent_id="media-agent")
    ws.ensure_root()
    src_mp4 = ws.workspace_root / "sample.mp4"
    _create_synthetic_mp4(src_mp4)

    repo = _FencedRepo()
    coord = IsolatedMediaCoordinator(model_repo=repo)
    worker = IsolatedMediaWorker(coordinator=coord, workspace_base_root=tmp_path, max_concurrency=2)

    # Unapproved job must NOT be claimed
    unapproved = coord.submit_job(
        tenant_id="tenant-a",
        agent_id="media-agent",
        capability="audio_process",
        title="Unapproved Extract",
        prompt_or_script="extract",
        params={"operation": "extract_audio", "input_paths": ["sample.mp4"], "output_path": "nope.mp3"},
        approved=False,
    )
    assert worker.claim_eligible_jobs(tenant_id="tenant-a") == []

    # Submit approved real FFmpeg jobs: extract_audio, trim, thumbnail
    j_audio = coord.submit_job(
        tenant_id="tenant-a",
        agent_id="media-agent",
        capability="audio_process",
        title="Extract Audio",
        prompt_or_script="extract audio",
        idempotency_key="real-audio-1",
        params={"operation": "extract_audio", "input_paths": ["sample.mp4"], "output_path": "out.mp3"},
        approved=True,
    )
    j_trim = coord.submit_job(
        tenant_id="tenant-a",
        agent_id="media-agent",
        capability="video_render",
        title="Trim Video",
        prompt_or_script="trim video",
        idempotency_key="real-trim-1",
        params={"operation": "trim", "input_paths": ["sample.mp4"], "output_path": "trimmed.mp4", "ffmpeg_params": {"start": "0", "duration": "0.5"}},
        approved=True,
    )
    j_thumb = coord.submit_job(
        tenant_id="tenant-a",
        agent_id="media-agent",
        capability="video_render",
        title="Thumbnail",
        prompt_or_script="thumb",
        idempotency_key="real-thumb-1",
        params={"operation": "thumbnail", "input_paths": ["sample.mp4"], "output_path": "thumb.png", "ffmpeg_params": {"timestamp": "00:00:00"}},
        approved=True,
    )

    results = await worker.run_once(tenant_id="tenant-a")
    assert len(results) == 3
    assert all(r.status == MediaJobStatus.COMPLETED for r in results)

    # Verify real files exist and are non-zero
    assert (ws.workspace_root / "out.mp3").stat().st_size > 0
    assert (ws.workspace_root / "trimmed.mp4").stat().st_size > 0
    assert (ws.workspace_root / "thumb.png").stat().st_size > 0

    # Verify assets registered strictly for tenant-a
    assets_a = coord.list_assets(tenant_id="tenant-a")
    assert len(assets_a) == 3
    assert all(a.metadata.get("probed") is True for a in assets_a)
    assert coord.list_assets(tenant_id="tenant-b") == []
    assert unapproved.job_id not in {a.job_id for a in assets_a}


@pytest.mark.asyncio
async def test_worker_missing_input_malformed_args_timeout_fencing_and_unknown(tmp_path: Path) -> None:
    ws = AgentWorkspace(base_root=tmp_path, tenant_id="tenant-a", agent_id="media-agent")
    ws.ensure_root()
    (ws.workspace_root / "in.mp4").write_bytes(b"placeholder")

    repo = _FencedRepo()
    coord = IsolatedMediaCoordinator(model_repo=repo)
    worker = IsolatedMediaWorker(coordinator=coord, workspace_base_root=tmp_path, timeout_seconds=1.0)

    # Missing input -> FAILED, zero assets
    j_missing = coord.submit_job(
        tenant_id="tenant-a",
        agent_id="media-agent",
        capability="audio_process",
        title="Missing",
        prompt_or_script="x",
        params={"operation": "convert", "input_paths": ["missing.mp4"], "output_path": "out.mp3"},
        approved=True,
    )
    res_missing = await worker.process_job(j_missing)
    assert res_missing.status == MediaJobStatus.FAILED
    assert coord.list_assets(tenant_id="tenant-a") == []

    # Malformed timestamp -> FAILED
    j_bad = coord.submit_job(
        tenant_id="tenant-a",
        agent_id="media-agent",
        capability="video_render",
        title="Bad Args",
        prompt_or_script="x",
        params={"operation": "trim", "input_paths": ["in.mp4"], "output_path": "o.mp4", "ffmpeg_params": {"start": "0;whoami", "duration": "1"}},
        approved=True,
    )
    res_bad = await worker.process_job(j_bad)
    assert res_bad.status == MediaJobStatus.FAILED

    # Timeout -> UNKNOWN, never re-claimed
    j_to = coord.submit_job(
        tenant_id="tenant-a",
        agent_id="media-agent",
        capability="audio_process",
        title="Timeout",
        prompt_or_script="x",
        approved=True,
    )

    async def _slow_worker(_spec):
        await asyncio.sleep(0.3)
        return {}

    unk = await coord.execute_job(tenant_id="tenant-a", job_id=j_to.job_id, worker=_slow_worker, timeout_seconds=0.05)
    assert unk.status == MediaJobStatus.UNKNOWN
    assert j_to.job_id not in {j.job_id for j in worker.claim_eligible_jobs(tenant_id="tenant-a")}

    # Stale fencing nonce rejected
    with pytest.raises(ConcurrentToolExecutionError):
        repo.commit_tool_execution("tenant-a", j_to.job_id, {"x": 1}, expected_nonce="wrong-nonce")


def test_media_worker_cli_entrypoint_help() -> None:
    res = subprocess.run(
        [sys.executable, "-m", "src.core.media_worker", "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Nexus Isolated Media Worker" in res.stdout
