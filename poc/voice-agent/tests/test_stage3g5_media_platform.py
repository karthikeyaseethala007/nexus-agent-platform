"""
Stage 3G.5 — Media Platform Integration & Operational Hardening Tests.

Exercises the complete integrated media workflow through FastAPI TestClient:
project create/edit/optimistic-conflict -> cost estimate -> approval-gated
deterministic asset generation -> real local FFmpeg/HyperFrames worker render ->
worker heartbeat/status -> tenant-isolated asset search & retrieval.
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
from src.core.media_adapters import AudioGenerationResult, AudioProviderCapabilities
from src.core.media_providers import ImageGenerationResult, ImageProviderCapabilities, RegisteredMediaProvider
from src.core.media_worker import IsolatedMediaWorker
from src.web.server import ControlPlaneDependencies, create_control_plane_app


class _PlatformMediaRepo:
    def __init__(self) -> None:
        self.usage_events: List[Dict[str, Any]] = []

    def health_check(self) -> bool:
        return True

    def record_usage_event(self, **kwargs: Any) -> None:
        self.usage_events.append(dict(kwargs))


def _jwt(secret: str, tenant_id: str) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": f"u-{tenant_id}",
            "tenant_id": tenant_id,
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


def test_complete_media_platform_workflow_and_worker_status(tmp_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("FFmpeg binary not installed locally.")

    secret = "stage3g5-signing-key-material-32-bytes-minimum!!"
    auth = PrincipalAuthenticator(signing_key=secret, issuer="nexus-test", audience="nexus-api")
    repo = _PlatformMediaRepo()
    app = create_control_plane_app(
        deps=ControlPlaneDependencies(strict_mode=False, authenticator=auth, model_repo=repo),
        strict_startup=False,
    )

    ws = AgentWorkspace(base_root=tmp_path, tenant_id="tenant-a", agent_id="media-worker")
    ws.ensure_root()

    class _FakeImg:
        capabilities = ImageProviderCapabilities(provider_id="img-p", estimated_cost_per_image_usd=0.04)

        async def generate_image(self, req):
            name = f"sc_{abs(hash(req.prompt)) % 10000}.png"
            subprocess.run(
                [ffmpeg, "-y", "-nostdin", "-f", "lavfi", "-i", "color=c=purple:s=160x120:d=1", "-vframes", "1", str(ws.workspace_root / name)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            return ImageGenerationResult(provider_job_id="img-1", status="COMPLETED", output_path=name, width=160, height=120, cost_usd=0.04)

    class _FakeAud:
        capabilities = AudioProviderCapabilities(provider_id="aud-p")

        async def synthesize(self, req):
            subprocess.run(
                [ffmpeg, "-y", "-nostdin", "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:a", "libmp3lame", str(ws.workspace_root / "vo.mp3")],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            return AudioGenerationResult(status="COMPLETED", output_path="vo.mp3", duration_sec=2.0, cost_usd=0.02)

    app.state.media_provider_router.register_provider(
        RegisteredMediaProvider(provider_id="img-p", kind="image", adapter=_FakeImg(), estimated_unit_cost_usd=0.04, credentials_configured=True)
    )
    app.state.media_provider_router.register_provider(
        RegisteredMediaProvider(provider_id="aud-p", kind="audio", adapter=_FakeAud(), estimated_unit_cost_usd=0.02, credentials_configured=True)
    )

    worker = IsolatedMediaWorker(coordinator=app.state.media_coordinator, workspace_base_root=tmp_path)
    app.state.media_worker = worker
    app.state.media_worker_executor = worker._run_worker_task

    client = TestClient(app)
    h_a = {"Authorization": f"Bearer {_jwt(secret, 'tenant-a')}"}
    h_b = {"Authorization": f"Bearer {_jwt(secret, 'tenant-b')}"}

    # Provider status exposes required flags & zero secrets
    provs = client.get("/api/v1/media/providers", headers=h_a).json()["providers"]
    assert len(provs) == 2
    assert provs[0]["live_tested"] is False and provs[0]["offline_tested"] is True

    # Worker status reports available
    assert client.get("/api/v1/media/worker/status", headers=h_a).json()["available"] is True

    # Create project & edit scenes with optimistic concurrency
    proj = client.post(
        "/api/v1/media/projects",
        headers=h_a,
        json={"title": "Stage 3G.5", "script_text": "One\nTwo", "scene_durations": [1.0, 1.0]},
    ).json()["project"]
    pid = proj["project_id"]

    assert client.patch(
        f"/api/v1/media/projects/{pid}",
        headers=h_a,
        json={"title": "Stage 3G.5 Edited", "expected_version": 99},
    ).status_code == 409

    edited = client.patch(
        f"/api/v1/media/projects/{pid}",
        headers=h_a,
        json={"title": "Stage 3G.5 Edited", "expected_version": 1},
    ).json()["project"]
    assert edited["version"] == 2

    # Cost estimate >= 0.05 -> prepare-assets requires approval
    est = client.post(
        f"/api/v1/media/projects/{pid}/estimate",
        headers=h_a,
        json={"visual_kind": "image", "generate_voiceover": True},
    ).json()
    assert est["requires_approval"] is True and est["estimated_cost_usd"] == 0.10

    assert client.post(
        f"/api/v1/media/projects/{pid}/prepare-assets",
        headers=h_a,
        json={"visual_kind": "image", "generate_voiceover": True, "approved": False},
    ).status_code == 409

    assert client.post(
        f"/api/v1/media/projects/{pid}/prepare-assets",
        headers=h_a,
        json={"visual_kind": "image", "generate_voiceover": True, "approved": True},
    ).status_code == 200

    # Render through worker -> execute -> asset search & tenant isolation
    rjob = client.post(f"/api/v1/media/projects/{pid}/render", headers=h_a, json={"approved": False}).json()["job"]
    assert client.post(f"/api/v1/media/jobs/{rjob['job_id']}/approve", headers=h_a).status_code == 200
    ex = client.post(f"/api/v1/media/jobs/{rjob['job_id']}/execute", headers=h_a).json()["job"]
    assert ex["status"] == "COMPLETED"
    asset_id = ex["output_asset_id"]

    # Asset search & retrieval scoped to tenant-a; tenant-b gets 404
    found = client.get(f"/api/v1/media/assets?project_id={pid}&query=final_render", headers=h_a).json()["assets"]
    assert len(found) == 1 and found[0]["asset_id"] == asset_id
    assert client.get(f"/api/v1/media/assets/{asset_id}", headers=h_a).status_code == 200
    assert client.get(f"/api/v1/media/assets/{asset_id}", headers=h_b).status_code == 404
    assert client.get(f"/api/v1/media/assets?project_id={pid}", headers=h_b).json()["assets"] == []
