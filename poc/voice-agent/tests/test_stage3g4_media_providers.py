"""
Stage 3G.4 — AI Media Provider Integration Tests.

Tests provider capability negotiation, credential isolation, SSRF URL & download
validation, rate/cost limits, approval/idempotency/UNKNOWN protection, FastAPI
provider endpoints, and full project orchestration with deterministic fake
providers feeding into the real local FFmpeg rendering pipeline.
"""

from __future__ import annotations

import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List

import jwt
import pytest
from fastapi.testclient import TestClient

from src.core.agent_workspace import AgentWorkspace
from src.core.auth import PrincipalAuthenticator
from src.core.media_adapters import (
    AudioGenerationResult,
    AudioProviderCapabilities,
    probe_media_metadata,
)
from src.core.media_providers import (
    ImageGenerationResult,
    ImageProviderCapabilities,
    MediaProviderCostLimitError,
    MediaProviderRateLimitError,
    MediaProviderRouter,
    MediaProviderSecurityError,
    RegisteredMediaProvider,
    validate_downloaded_bytes,
    validate_provider_download_url,
)
from src.core.media_worker import IsolatedMediaWorker
from src.core.media_workspace import IsolatedMediaCoordinator, MediaExecutionError, MediaJobStatus
from src.web.server import ControlPlaneDependencies, create_control_plane_app


class _FakeModelManager:
    def __init__(self, creds: Dict[tuple, str]) -> None:
        self._creds = creds

    def get_tenant_credential(self, tenant_id: str, provider: str) -> str:
        return self._creds.get((tenant_id, provider), "")


class _UsageRepo:
    def __init__(self) -> None:
        self.usage_events: List[Dict[str, Any]] = []

    def health_check(self) -> bool:
        return True

    def record_usage_event(self, **kwargs: Any) -> None:
        self.usage_events.append(dict(kwargs))


def test_ssrf_download_url_and_payload_validation() -> None:
    for bad in (
        "http://example.com/a.png",
        "https://localhost/a.png",
        "https://127.0.0.1/a.png",
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.5/internal.mp4",
    ):
        with pytest.raises(MediaProviderSecurityError):
            validate_provider_download_url(bad)

    with pytest.raises(MediaProviderSecurityError):
        validate_provider_download_url("https://8.8.8.8/a.png", allowed_hosts=["cdn.example.com"])

    assert validate_provider_download_url("https://8.8.8.8/a.png", allowed_hosts=["8.8.8.8"]) == "https://8.8.8.8/a.png"

    with pytest.raises(MediaProviderSecurityError):
        validate_downloaded_bytes(b"<!DOCTYPE html><html>err</html>", expected_kind="image")

    assert validate_downloaded_bytes(b"\x89PNG\r\n\x1a\n...", expected_kind="image")


def test_provider_router_credentials_tenant_auth_rate_and_cost_limits() -> None:
    mm = _FakeModelManager({("tenant-a", "img-prov"): "secret-from-mm"})
    router = MediaProviderRouter(model_manager=mm)

    class _DummyImg:
        capabilities = ImageProviderCapabilities(provider_id="img-prov", estimated_cost_per_image_usd=0.04)

    router.register_provider(
        RegisteredMediaProvider(
            provider_id="img-prov",
            kind="image",
            adapter=_DummyImg(),
            model_id="flux-test",
            estimated_unit_cost_usd=0.04,
            rate_limit_per_minute=2,
            allowed_tenants={"tenant-a"},
        )
    )

    # Tenant B blocked
    with pytest.raises(MediaProviderSecurityError):
        router.select_provider(tenant_id="tenant-b", kind="image")

    # Cost cap enforced
    with pytest.raises(MediaProviderCostLimitError):
        router.select_provider(tenant_id="tenant-a", kind="image", max_cost_usd=0.01)

    # Credential check succeeds for tenant-a & rate limit trips on 3rd call
    assert router.select_provider(tenant_id="tenant-a", kind="image", require_credentials=True).provider_id == "img-prov"
    assert router.select_provider(tenant_id="tenant-a", kind="image", require_credentials=True).provider_id == "img-prov"
    with pytest.raises(MediaProviderRateLimitError):
        router.select_provider(tenant_id="tenant-a", kind="image", require_credentials=True)


@pytest.mark.asyncio
async def test_project_asset_generation_idempotency_unknown_and_real_ffmpeg_render(tmp_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("FFmpeg binary not installed locally.")

    ws = AgentWorkspace(base_root=tmp_path, tenant_id="tenant-a", agent_id="media-worker")
    ws.ensure_root()

    img_calls = 0

    class _DetImageProvider:
        capabilities = ImageProviderCapabilities(provider_id="det-img", estimated_cost_per_image_usd=0.03)

        async def generate_image(self, req):
            nonlocal img_calls
            img_calls += 1
            if "ambiguous" in req.prompt.lower():
                return ImageGenerationResult(provider_job_id="j-unk", status="UNKNOWN")
            out_name = f"gen_{img_calls}.png"
            subprocess.run(
                [ffmpeg, "-y", "-nostdin", "-f", "lavfi", "-i", "color=c=teal:s=160x120:d=1", "-vframes", "1", str(ws.workspace_root / out_name)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            return ImageGenerationResult(provider_job_id=f"j-{img_calls}", status="COMPLETED", output_path=out_name, width=160, height=120, cost_usd=0.03)

    class _DetAudioProvider:
        capabilities = AudioProviderCapabilities(provider_id="det-aud")

        async def synthesize(self, req):
            out_name = "gen_vo.mp3"
            subprocess.run(
                [ffmpeg, "-y", "-nostdin", "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:a", "libmp3lame", str(ws.workspace_root / out_name)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            return AudioGenerationResult(status="COMPLETED", output_path=out_name, duration_sec=2.0, cost_usd=0.02)

    repo = _UsageRepo()
    router = MediaProviderRouter(model_repo=repo)
    router.register_provider(RegisteredMediaProvider(provider_id="det-img", kind="image", adapter=_DetImageProvider(), estimated_unit_cost_usd=0.03, credentials_configured=True))
    router.register_provider(RegisteredMediaProvider(provider_id="det-aud", kind="audio", adapter=_DetAudioProvider(), estimated_unit_cost_usd=0.02, credentials_configured=True))

    coord = IsolatedMediaCoordinator(model_repo=repo, approval_cost_threshold_usd=0.05, provider_router=router)
    worker = IsolatedMediaWorker(coordinator=coord, workspace_base_root=tmp_path)

    proj = coord.create_project(
        tenant_id="tenant-a",
        title="AI Assisted Launch",
        script_text="Scene one visual.\n\nScene two visual.",
        scene_durations=[1.0, 1.0],
        output_filename="ai_rendered.mp4",
    )

    # Estimated cost = 2*0.03 + 0.02 = 0.08 >= 0.05 -> requires approval
    with pytest.raises(PermissionError, match="approval"):
        await coord.prepare_project_assets(tenant_id="tenant-a", project_id=proj.project_id, generate_voiceover=True, approved=False)

    # Approved -> generates 2 PNGs + 1 MP3 and binds to project
    prepared = await coord.prepare_project_assets(tenant_id="tenant-a", project_id=proj.project_id, generate_voiceover=True, approved=True)
    assert img_calls == 2
    assert prepared.voiceover_path == "gen_vo.mp3"
    assert len(repo.usage_events) == 2

    # Idempotent retry does not re-call provider
    await coord.prepare_project_assets(tenant_id="tenant-a", project_id=proj.project_id, generate_voiceover=True, approved=True)
    assert img_calls == 2

    # Render through real local FFmpeg worker
    rjob = coord.submit_project_render(tenant_id="tenant-a", project_id=proj.project_id, approved=True)
    res = await worker.run_once(tenant_id="tenant-a")
    assert res[0].status == MediaJobStatus.COMPLETED
    meta = await probe_media_metadata(ws.workspace_root / "ai_rendered.mp4")
    assert meta["probed"] is True and meta["stream_count"] >= 3

    # UNKNOWN provider outcome blocks automatic retry
    unk_proj = coord.create_project(tenant_id="tenant-a", title="Unk", script_text="Ambiguous scene")
    with pytest.raises(MediaExecutionError, match="UNKNOWN"):
        await coord.prepare_project_assets(tenant_id="tenant-a", project_id=unk_proj.project_id, approved=True)
    with pytest.raises(MediaExecutionError, match="UNKNOWN"):
        await coord.prepare_project_assets(tenant_id="tenant-a", project_id=unk_proj.project_id, approved=True)


def test_media_providers_api_endpoints() -> None:
    secret = "stage3g4-signing-key-material-32-bytes-minimum!!"
    auth = PrincipalAuthenticator(signing_key=secret, issuer="nexus-test", audience="nexus-api")
    app = create_control_plane_app(
        deps=ControlPlaneDependencies(strict_mode=False, authenticator=auth, model_repo=_UsageRepo()),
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

    assert client.get("/api/v1/media/providers", headers=h).status_code == 200
    proj = client.post("/api/v1/media/projects", headers=h, json={"title": "P1", "script_text": "Hello"}).json()["project"]
    # No providers registered -> 400 ERR_MEDIA_PROVIDER_FAILED
    prep = client.post(f"/api/v1/media/projects/{proj['project_id']}/prepare-assets", headers=h, json={"approved": True})
    assert prep.status_code == 400
