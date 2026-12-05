"""
Stage 3H.1 — Unified Agent-to-Media Orchestration Tests.

Verifies:
- Tenant-scoped MCP media tool discovery & argument/identity validation
- Approval enforcement & cost estimation before paid generation
- Conversation-to-project association in AgentMemoryStore
- End-to-end authorized agent -> MCPToolBridge -> deterministic providers ->
  IsolatedMediaWorker (real local FFmpeg) -> registered asset retrieval
"""

from __future__ import annotations

import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import jwt
import pytest
from fastapi.testclient import TestClient

from src.core.agent_workspace import AgentWorkspace
from src.core.auth import PrincipalAuthenticator
from src.core.media_adapters import AudioGenerationResult, AudioProviderCapabilities, probe_media_metadata
from src.core.media_providers import ImageGenerationResult, ImageProviderCapabilities, RegisteredMediaProvider
from src.core.media_worker import IsolatedMediaWorker
from src.core.media_workspace import IsolatedMediaCoordinator
from src.tools.mcp_bridge import MCPToolBridge, TenantScopedMCPRegistry
from src.tools.media_tools import MEDIA_TOOL_NAMES, register_media_tools_in_mcp
from src.web.server import ControlPlaneDependencies, create_control_plane_app


class _AgentMediaRepo:
    def __init__(self) -> None:
        self.agents: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.usage_events: List[Dict[str, Any]] = []
        self.memory: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}

    def health_check(self) -> bool:
        return True

    def create_agent(self, tenant_id: str, agent: Dict[str, Any], *, actor_id: str = "system") -> Dict[str, Any]:
        rec = dict(agent, tenant_id=tenant_id, revoked=False, version=1, enabled=True)
        self.agents[(tenant_id, rec["agent_id"])] = rec
        return rec

    def get_agent(self, tenant_id: str, agent_id: str) -> Optional[Dict[str, Any]]:
        return self.agents.get((tenant_id, agent_id))

    def list_model_configs(self, tenant_id: str) -> List[Dict[str, Any]]:
        return [{"model_id": "openrouter/gpt-4o-mini", "enabled": True, "credential_mode": "CENTRAL"}]

    def record_usage_event(self, **kwargs: Any) -> None:
        self.usage_events.append(dict(kwargs))

    def upsert_agent_memory(self, **kwargs: Any) -> None:
        key = (kwargs["tenant_id"], kwargs["agent_id"], kwargs["namespace"], kwargs["key"])
        self.memory[key] = dict(kwargs)

    def get_agent_memory(self, *, tenant_id: str, agent_id: str, namespace: str, key: str) -> Optional[Dict[str, Any]]:
        return self.memory.get((tenant_id, agent_id, namespace, key))


@pytest.mark.asyncio
async def test_mcp_media_tool_discovery_and_security_controls() -> None:
    reg = TenantScopedMCPRegistry()
    coord = IsolatedMediaCoordinator()
    register_media_tools_in_mcp(registry=reg, tenant_id="tenant-a", coordinator=coord)

    # Tenant A discovers only allowed tools; Tenant B discovers nothing
    found_a = await reg.discover_tools(tenant_id="tenant-a", allowed_tools=["media_create_project", "media_list_projects"])
    assert {t["name"] for t in found_a} == {"media_create_project", "media_list_projects"}
    assert await reg.discover_tools(tenant_id="tenant-b", allowed_tools=list(MEDIA_TOOL_NAMES)) == []

    bridge = MCPToolBridge(enabled_tools=list(MEDIA_TOOL_NAMES), registry=reg, strict_mode=True)

    # Reserved identity override blocked
    bad_ctx = await bridge.execute_tool(
        "media_list_projects",
        {"tenant_id": "tenant-b"},
        tenant_id="tenant-a",
        agent_id="a1",
    )
    assert bad_ctx["status"] == "error" and bad_ctx["error_code"] == "FORBIDDEN_ARGUMENT_OVERRIDE"

    # Invalid schema arguments rejected
    bad_args = await bridge.execute_tool(
        "media_create_project",
        {"title": ""},
        tenant_id="tenant-a",
        agent_id="a1",
        user_confirmed=True,
    )
    assert bad_args["status"] == "error"


def test_end_to_end_agent_to_media_workflow_with_real_ffmpeg(tmp_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("FFmpeg binary not installed locally.")

    secret = "stage3h1-signing-key-material-32-bytes-minimum!!"
    auth = PrincipalAuthenticator(signing_key=secret, issuer="nexus-test", audience="nexus-api")
    repo = _AgentMediaRepo()
    repo.create_agent(
        "tenant-a",
        {
            "agent_id": "creator-agent",
            "name": "Creator",
            "model_id": "openrouter/gpt-4o-mini",
            "credential_mode": "CENTRAL",
            "system_prompt": "Create media projects.",
        },
    )

    app = create_control_plane_app(
        deps=ControlPlaneDependencies(strict_mode=False, authenticator=auth, model_repo=repo),
        strict_startup=False,
    )

    ws = AgentWorkspace(base_root=tmp_path, tenant_id="tenant-a", agent_id="creator-agent")
    ws.ensure_root()

    class _FakeImg:
        capabilities = ImageProviderCapabilities(provider_id="img-p", estimated_cost_per_image_usd=0.04)

        async def generate_image(self, req):
            name = f"sc_{abs(hash(req.prompt)) % 10000}.png"
            subprocess.run(
                [ffmpeg, "-y", "-nostdin", "-f", "lavfi", "-i", "color=c=orange:s=160x120:d=1", "-vframes", "1", str(ws.workspace_root / name)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            return ImageGenerationResult(provider_job_id="i1", status="COMPLETED", output_path=name, width=160, height=120, cost_usd=0.04)

    class _FakeAud:
        capabilities = AudioProviderCapabilities(provider_id="aud-p")

        async def synthesize(self, req):
            subprocess.run(
                [ffmpeg, "-y", "-nostdin", "-f", "lavfi", "-i", "sine=frequency=440:duration=4", "-c:a", "libmp3lame", str(ws.workspace_root / "vo.mp3")],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            return AudioGenerationResult(status="COMPLETED", output_path="vo.mp3", duration_sec=4.0, cost_usd=0.02)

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
    now = int(time.time())
    tok_a = jwt.encode(
        {"sub": "u1", "tenant_id": "tenant-a", "permissions": ["agent:read", "agent:write"], "iat": now, "exp": now + 300, "jti": str(uuid.uuid4()), "iss": "nexus-test", "aud": "nexus-api"},
        secret, algorithm="HS256",
    )
    tok_b = jwt.encode(
        {"sub": "u2", "tenant_id": "tenant-b", "permissions": ["agent:read", "agent:write"], "iat": now, "exp": now + 300, "jti": str(uuid.uuid4()), "iss": "nexus-test", "aud": "nexus-api"},
        secret, algorithm="HS256",
    )
    h_a = {"Authorization": f"Bearer {tok_a}"}
    h_b = {"Authorization": f"Bearer {tok_b}"}

    # 1. Unconfirmed call returns AWAITING_APPROVAL + cost estimate
    pending = client.post(
        "/api/v1/agents/creator-agent/media-workflow",
        headers=h_a,
        json={"session_id": "sess-media-1", "title": "Agent Video", "script_text": "Scene A\nScene B", "generate_voiceover": True, "user_confirmed": False},
    )
    assert pending.status_code == 200
    assert pending.json()["status"] == "AWAITING_APPROVAL"
    assert pending.json()["estimate"]["estimated_cost_usd"] == 0.10

    # 2. Confirmed call executes full workflow -> real FFmpeg render -> returns asset
    done = client.post(
        "/api/v1/agents/creator-agent/media-workflow",
        headers=h_a,
        json={"session_id": "sess-media-1", "title": "Agent Video", "script_text": "Scene A\nScene B", "generate_voiceover": True, "user_confirmed": True},
    )
    assert done.status_code == 200, done.text
    body = done.json()
    assert body["status"] == "COMPLETED"
    assert body["asset"]["filename"] == "final_render.mp4"

    # 3. Conversation-to-project reference stored in AgentMemoryStore
    mem = app.state.agent_memory.get(
        tenant_id="tenant-a",
        agent_id="creator-agent",
        namespace="conversation_media",
        key="session:sess-media-1:project",
    )
    assert mem is not None and mem.value["project_id"] == body["project_id"]

    # 4. Tenant B cannot invoke Tenant A's agent or read its asset
    assert client.post(
        "/api/v1/agents/creator-agent/media-workflow",
        headers=h_b,
        json={"session_id": "s2", "title": "X", "script_text": "Y", "user_confirmed": True},
    ).status_code == 403
    assert client.get(f"/api/v1/media/assets/{body['asset']['asset_id']}", headers=h_b).status_code == 404
