"""
Stage 3G.1 — AI Media Generation Engine Tests.

Covers video/audio/Whisper/HyperFrames adapters, FFmpeg argument safety & workspace
path containment, durable 8-state media job lifecycle, fencing, UNKNOWN no-redispatch,
output validation, asset registration, cost attribution, and FastAPI UI/API wiring.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import jwt
import pytest
from fastapi.testclient import TestClient

from src.core.agent_workspace import AgentWorkspace, WorkspaceApprovalRequiredError
from src.core.auth import PrincipalAuthenticator
from src.core.media_adapters import (
    FFmpegProcessor,
    FFmpegValidationError,
    HyperFramesCompositionSpec,
    HyperFramesScene,
    TranscriptionResult,
    TranscriptionSegment,
    UnsupportedMediaCapabilityError,
    VideoGenerationRequest,
    VideoProviderCapabilities,
    validate_video_request,
)
from src.core.media_workspace import (
    IsolatedMediaCoordinator,
    MediaExecutionError,
    MediaJobStatus,
)
from src.web.server import ControlPlaneDependencies, create_control_plane_app


class _MediaStubRepo:
    def __init__(self) -> None:
        self.usage_events: List[Dict[str, Any]] = []
        self.executions: Dict[Tuple[str, str], Dict[str, Any]] = {}

    def health_check(self) -> bool:
        return True

    def register_tool_execution(self, tenant_id: str, eid: str, tool_name: str, args: Dict[str, Any], **_kw: Any) -> bool:
        self.executions[(tenant_id, eid)] = {"status": "PENDING", "nonce": None}
        return True

    def start_tool_execution_fenced(self, tenant_id: str, eid: str) -> str:
        rec = self.executions[(tenant_id, eid)]
        rec["status"] = "EXECUTING"
        rec["nonce"] = "nonce-1"
        return "nonce-1"

    def commit_tool_execution(self, tenant_id: str, eid: str, result_payload: Dict[str, Any], expected_nonce: Optional[str] = None) -> None:
        rec = self.executions[(tenant_id, eid)]
        rec["status"] = "COMMITTED"
        rec["result_payload"] = result_payload

    def fail_tool_execution(self, tenant_id: str, eid: str, error_details: str = "", is_ambiguous: bool = False, **_kw: Any) -> None:
        self.executions[(tenant_id, eid)]["status"] = "UNKNOWN" if is_ambiguous else "FAILED"

    def record_usage_event(self, **kwargs: Any) -> None:
        self.usage_events.append(dict(kwargs))


def test_video_capability_negotiation_whisper_srt_and_hyperframes() -> None:
    caps = VideoProviderCapabilities(
        provider_id="test-vid",
        supports_text_to_video=True,
        supports_image_to_video=False,
        max_duration_sec=10.0,
    )
    validate_video_request(caps, VideoGenerationRequest(mode="text_to_video", prompt_or_script="Sunset", duration_sec=5.0))

    with pytest.raises(UnsupportedMediaCapabilityError):
        validate_video_request(caps, VideoGenerationRequest(mode="image_to_video", prompt_or_script="Animate", image_ref="a.png"))

    with pytest.raises(UnsupportedMediaCapabilityError):
        validate_video_request(caps, VideoGenerationRequest(mode="text_to_video", prompt_or_script="Too long", duration_sec=25.0))

    tr = TranscriptionResult(
        status="COMPLETED",
        language="en",
        text="Hello world.",
        segments=(TranscriptionSegment(index=1, start_sec=0.0, end_sec=1.5, text="Hello world."),),
    )
    srt = tr.to_srt()
    assert "00:00:00,000 --> 00:00:01,500" in srt
    assert "Hello world." in srt

    hf = HyperFramesCompositionSpec(
        workflow_type="explainer",
        title="Nexus Demo",
        scenes=(HyperFramesScene(scene_id="s1", duration_sec=3.0, visual_prompt="Intro"),),
    )
    hf.validate()


@pytest.mark.asyncio
async def test_ffmpeg_argument_safety_path_containment_and_output_validation(tmp_path: Path) -> None:
    ws = AgentWorkspace(base_root=tmp_path, tenant_id="tenant-a", agent_id="media-1")
    ws.ensure_root()
    in_file = ws.workspace_root / "clip.mp4"
    in_file.write_bytes(b"fake-mp4-bytes")

    class _FakeFFmpegRunner:
        async def run_args(self, args, *, timeout_seconds: float):
            # Create non-empty output file at args[-1]
            Path(args[-1]).write_bytes(b"mp3-data")
            return (0, "", "")

    proc = FFmpegProcessor(workspace=ws, runner=_FakeFFmpegRunner())

    # Rejects shell injection in trim timestamps
    with pytest.raises(FFmpegValidationError):
        proc.build_args(
            operation="trim",
            input_paths=["clip.mp4"],
            output_path="out.mp4",
            params={"start": "0; rm -rf /", "duration": "2"},
            approved=True,
        )

    # Rejects path traversal outside workspace
    with pytest.raises(WorkspaceApprovalRequiredError):
        proc.build_args(operation="convert", input_paths=["../../outside.mp4"], output_path="out.mp4", approved=True)

    # Valid argument array execution produces validated output
    out = await proc.execute(
        operation="extract_audio",
        input_paths=["clip.mp4"],
        output_path="audio.mp3",
        approved=True,
    )
    assert out.exists() and out.read_bytes() == b"mp3-data"


@pytest.mark.asyncio
async def test_durable_media_coordinator_lifecycle_fencing_and_unknown_guard() -> None:
    repo = _MediaStubRepo()
    coord = IsolatedMediaCoordinator(model_repo=repo)

    # Idempotent submission & approval enforcement
    j1 = coord.submit_job(
        tenant_id="tenant-a",
        capability="text_to_video",
        title="Promo",
        prompt_or_script="Launch clip",
        idempotency_key="m-idem-1",
        estimated_cost_usd=0.20,
    )
    assert j1.status == MediaJobStatus.AWAITING_APPROVAL
    assert coord.submit_job(
        tenant_id="tenant-a",
        capability="text_to_video",
        title="Promo",
        prompt_or_script="Launch clip",
        idempotency_key="m-idem-1",
    ).job_id == j1.job_id

    with pytest.raises(PermissionError):
        await coord.execute_job(tenant_id="tenant-a", job_id=j1.job_id, worker=lambda _: asyncio.sleep(0))

    coord.approve_job(tenant_id="tenant-a", job_id=j1.job_id)

    async def _good_worker(_spec):
        return {"filename": "promo.mp4", "mime_type": "video/mp4", "size_bytes": 1024, "cost_usd": 0.15}

    done = await coord.execute_job(tenant_id="tenant-a", job_id=j1.job_id, worker=_good_worker)
    assert done.status == MediaJobStatus.COMPLETED
    assert done.output_asset_id is not None
    assert len(coord.list_assets(tenant_id="tenant-a")) == 1
    assert len(coord.list_assets(tenant_id="tenant-b")) == 0
    assert repo.usage_events[0]["cost_usd"] == 0.15

    # Timeout -> UNKNOWN -> never auto-redispatched
    j_hang = coord.submit_job(
        tenant_id="tenant-a",
        capability="voiceover",
        title="VO",
        prompt_or_script="Hello",
        idempotency_key="m-hang-1",
        approved=True,
    )

    async def _hang_worker(_spec):
        await asyncio.sleep(0.4)
        return {}

    unk = await coord.execute_job(tenant_id="tenant-a", job_id=j_hang.job_id, worker=_hang_worker, timeout_seconds=0.05)
    assert unk.status == MediaJobStatus.UNKNOWN

    with pytest.raises(MediaExecutionError, match="UNKNOWN"):
        await coord.execute_job(tenant_id="tenant-a", job_id=j_hang.job_id, worker=_good_worker)


def test_media_engine_api_endpoints_and_worker_isolation() -> None:
    secret = "stage3g1-signing-key-material-32-bytes-minimum!!"
    auth = PrincipalAuthenticator(signing_key=secret, issuer="nexus-test", audience="nexus-api")
    app = create_control_plane_app(
        deps=ControlPlaneDependencies(strict_mode=False, authenticator=auth, model_repo=_MediaStubRepo()),
        strict_startup=False,
    )
    client = TestClient(app)
    now = int(time.time())
    tok = jwt.encode(
        {
            "sub": "u1",
            "tenant_id": "tenant-a",
            "permissions": ["agent:read", "agent:write", "tool:approve"],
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

    j = client.post(
        "/api/v1/media/jobs",
        headers=h,
        json={"capability": "transcription", "title": "Meeting", "prompt_or_script": "call.wav", "idempotency_key": "api-m-1"},
    ).json()["job"]
    assert j["status"] == "AWAITING_APPROVAL"

    # Without an isolated worker configured, execute returns 503
    assert client.post(f"/api/v1/media/jobs/{j['job_id']}/approve", headers=h).json()["job"]["status"] == "APPROVED"
    assert client.post(f"/api/v1/media/jobs/{j['job_id']}/execute", headers=h).status_code == 503

    # Attach isolated worker -> executes & registers asset
    async def _worker(_spec):
        return {"filename": "call.srt", "mime_type": "text/plain", "size_bytes": 128, "cost_usd": 0.01}

    app.state.media_worker_executor = _worker
    ex = client.post(f"/api/v1/media/jobs/{j['job_id']}/execute", headers=h)
    assert ex.status_code == 200 and ex.json()["job"]["status"] == "COMPLETED"
    assert len(client.get("/api/v1/media/assets", headers=h).json()["assets"]) == 1
