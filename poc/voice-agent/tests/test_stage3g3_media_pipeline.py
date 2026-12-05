"""
Stage 3G.3 — Complete Local Media Production Pipeline Tests.

Exercises real FFmpeg operations (concat, mix_audio, normalize_volume,
burn_subtitles/mov_text, convert), HyperFramesFFmpegRenderer multi-scene
composition, audio/subtitle synchronization validation, temp cleanup,
thumbnail generation, ffprobe verification, and FastAPI project endpoints.
"""

from __future__ import annotations

import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Dict

import jwt
import pytest
from fastapi.testclient import TestClient

from src.core.agent_workspace import AgentWorkspace
from src.core.auth import PrincipalAuthenticator
from src.core.media_adapters import (
    FFmpegProcessor,
    FFmpegValidationError,
    SubprocessFFmpegRunner,
    TranscriptionSegment,
    probe_media_metadata,
    validate_audio_subtitle_sync,
)
from src.core.media_worker import IsolatedMediaWorker
from src.core.media_workspace import IsolatedMediaCoordinator, MediaJobStatus
from src.web.server import ControlPlaneDependencies, create_control_plane_app


def _ffmpeg_or_skip() -> str:
    ff = shutil.which("ffmpeg")
    if not ff:
        pytest.skip("FFmpeg binary not installed locally.")
    return ff


def _gen_mp4(ffmpeg: str, target: Path, *, duration: float = 1.0, color: str = "blue") -> None:
    subprocess.run(
        [
            ffmpeg, "-y", "-nostdin",
            "-f", "lavfi", "-i", f"color=c={color}:s=160x120:d={duration}:r=24",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
            str(target),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _gen_png(ffmpeg: str, target: Path) -> None:
    subprocess.run(
        [
            ffmpeg, "-y", "-nostdin",
            "-f", "lavfi", "-i", "color=c=green:s=160x120:d=1",
            "-vframes", "1",
            str(target),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _gen_mp3(ffmpeg: str, target: Path, *, duration: float = 2.0, freq: int = 330) -> None:
    subprocess.run(
        [
            ffmpeg, "-y", "-nostdin",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={duration}",
            "-c:a", "libmp3lame",
            str(target),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


@pytest.mark.asyncio
async def test_real_ffmpeg_concat_mix_normalize_subtitles_and_convert(tmp_path: Path) -> None:
    ffmpeg = _ffmpeg_or_skip()
    ws = AgentWorkspace(base_root=tmp_path, tenant_id="tenant-a", agent_id="media-ops")
    ws.ensure_root()

    _gen_mp4(ffmpeg, ws.workspace_root / "c1.mp4", duration=0.5, color="red")
    _gen_mp4(ffmpeg, ws.workspace_root / "c2.mp4", duration=0.5, color="blue")
    _gen_mp3(ffmpeg, ws.workspace_root / "a1.mp3", duration=0.5, freq=440)
    _gen_mp3(ffmpeg, ws.workspace_root / "a2.mp3", duration=0.5, freq=660)
    (ws.workspace_root / "subs.srt").write_text("1\n00:00:00,000 --> 00:00:00,800\nHello Nexus\n", encoding="utf-8")

    proc = FFmpegProcessor(workspace=ws, runner=SubprocessFFmpegRunner())

    concat_out = await proc.execute(operation="concat", input_paths=["c1.mp4", "c2.mp4"], output_path="concat.mp4", approved=True)
    assert (await probe_media_metadata(concat_out))["probed"] is True

    mix_out = await proc.execute(operation="mix_audio", input_paths=["a1.mp3", "a2.mp3"], output_path="mixed.mp3", approved=True)
    assert mix_out.stat().st_size > 0

    norm_out = await proc.execute(operation="normalize_volume", input_paths=["mixed.mp3"], output_path="norm.mp3", approved=True)
    assert norm_out.stat().st_size > 0

    sub_out = await proc.execute(operation="burn_subtitles", input_paths=["concat.mp4", "subs.srt"], output_path="subbed.mp4", approved=True)
    sub_meta = await probe_media_metadata(sub_out)
    assert sub_meta["probed"] is True and sub_meta["stream_count"] >= 3  # video + audio + mov_text subtitle

    conv_out = await proc.execute(operation="convert", input_paths=["norm.mp3"], output_path="norm.wav", approved=True)
    assert conv_out.stat().st_size > 0


def test_audio_subtitle_sync_rejects_mismatched_duration() -> None:
    with pytest.raises(FFmpegValidationError, match="mismatches"):
        validate_audio_subtitle_sync(target_duration_sec=4.0, audio_duration_sec=10.0)

    with pytest.raises(FFmpegValidationError, match="Overlapping"):
        validate_audio_subtitle_sync(
            target_duration_sec=4.0,
            segments=[
                TranscriptionSegment(index=1, start_sec=0.0, end_sec=2.5, text="First"),
                TranscriptionSegment(index=2, start_sec=2.0, end_sec=3.5, text="Overlap"),
            ],
        )


@pytest.mark.asyncio
async def test_complete_script_to_video_project_render_pipeline(tmp_path: Path) -> None:
    ffmpeg = _ffmpeg_or_skip()
    ws = AgentWorkspace(base_root=tmp_path, tenant_id="tenant-a", agent_id="media-worker")
    ws.ensure_root()

    _gen_mp4(ffmpeg, ws.workspace_root / "intro.mp4", duration=1.5, color="navy")
    _gen_png(ffmpeg, ws.workspace_root / "slide.png")
    _gen_mp3(ffmpeg, ws.workspace_root / "vo.mp3", duration=2.0, freq=520)
    _gen_mp3(ffmpeg, ws.workspace_root / "bgm.mp3", duration=2.0, freq=220)

    coord = IsolatedMediaCoordinator()
    worker = IsolatedMediaWorker(coordinator=coord, workspace_base_root=tmp_path)

    proj = coord.create_project(
        tenant_id="tenant-a",
        title="Nexus Product Launch",
        script_text="Welcome to Nexus.\n\nModular multi-agent workflows.",
        scene_assets=["intro.mp4", "slide.png"],
        scene_durations=[1.0, 1.0],
        voiceover_path="vo.mp3",
        background_audio_path="bgm.mp3",
        output_filename="launch_final.mp4",
    )
    assert len(proj.scenes) == 2

    job = coord.submit_project_render(tenant_id="tenant-a", project_id=proj.project_id, approved=False)
    assert job.status == MediaJobStatus.AWAITING_APPROVAL
    assert worker.claim_eligible_jobs(tenant_id="tenant-a") == []

    coord.approve_job(tenant_id="tenant-a", job_id=job.job_id)
    results = await worker.run_once(tenant_id="tenant-a")
    assert len(results) == 1
    assert results[0].status == MediaJobStatus.COMPLETED

    final_mp4 = ws.workspace_root / "launch_final.mp4"
    thumb_png = ws.workspace_root / "launch_final_thumb.png"
    assert final_mp4.exists() and final_mp4.stat().st_size > 0
    assert thumb_png.exists() and thumb_png.stat().st_size > 0

    meta = await probe_media_metadata(final_mp4)
    assert meta["probed"] is True
    assert meta["stream_count"] >= 3  # video + audio + mov_text subtitles
    assert 1.5 <= meta["duration_sec"] <= 2.5

    # Temporary _hf_* files cleaned up
    assert list(ws.workspace_root.glob("_hf_*")) == []

    # Final asset registered strictly for tenant-a
    assert len(coord.list_assets(tenant_id="tenant-a")) == 1
    assert coord.list_assets(tenant_id="tenant-b") == []


def test_media_project_api_endpoints() -> None:
    secret = "stage3g3-signing-key-material-32-bytes-minimum!!"
    auth = PrincipalAuthenticator(signing_key=secret, issuer="nexus-test", audience="nexus-api")
    app = create_control_plane_app(
        deps=ControlPlaneDependencies(strict_mode=False, authenticator=auth),
        strict_startup=False,
    )
    client = TestClient(app)
    now = int(time.time())
    tok = jwt.encode(
        {
            "sub": "u1",
            "tenant_id": "tenant-a",
            "permissions": ["agent:read", "agent:write"],
            "iat": now,
            "exp": now + 300,
            "jti": str(uuid.uuid4()),
            "iss": "nexus-test",
            "aud": "nexus-api",
        },
        secret,
        algorithm="HS256",
    )
    h = {"Authorization": f"Bearer {tok}"}

    p = client.post(
        "/api/v1/media/projects",
        headers=h,
        json={"title": "Demo", "script_text": "Line 1\nLine 2", "scene_assets": ["a.mp4", "b.png"]},
    )
    assert p.status_code == 200
    pid = p.json()["project"]["project_id"]
    assert len(client.get("/api/v1/media/projects", headers=h).json()["projects"]) == 1

    r = client.post(f"/api/v1/media/projects/{pid}/render", headers=h, json={"approved": False})
    assert r.status_code == 200 and r.json()["job"]["status"] == "AWAITING_APPROVAL"
