"""
Offline tests for Nexus Platform UI (/platform), Media Workspace APIs,
MCP server listing, and n8n status endpoints.
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

import jwt
from fastapi.testclient import TestClient

from src.core.auth import PrincipalAuthenticator
from src.web.server import ControlPlaneDependencies, create_control_plane_app


class _PlatformStubRepo:
    def __init__(self) -> None:
        self.agents: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.executions: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.sessions: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.events: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}

    def health_check(self) -> bool:
        return True

    def create_agent(self, tenant_id: str, agent: Dict[str, Any], *, actor_id: str = "system") -> Dict[str, Any]:
        rec = dict(agent, tenant_id=tenant_id, revoked=False, version=1, enabled=bool(agent.get("enabled", True)))
        self.agents[(tenant_id, rec["agent_id"])] = rec
        return rec

    def upsert_agent(self, tenant_id: str, agent: Dict[str, Any], *, actor_id: str = "system") -> Dict[str, Any]:
        return self.create_agent(tenant_id, agent, actor_id=actor_id)

    def get_agent(self, tenant_id: str, agent_id: str) -> Optional[Dict[str, Any]]:
        return self.agents.get((tenant_id, agent_id))

    def list_agents(self, tenant_id: str) -> List[Dict[str, Any]]:
        return [v for (t, _), v in self.agents.items() if t == tenant_id]

    def set_agent_enabled(self, tenant_id: str, agent_id: str, *, enabled: bool, **_kw: Any) -> Dict[str, Any]:
        rec = self.agents[(tenant_id, agent_id)]
        rec["enabled"] = bool(enabled)
        return rec

    def update_agent(self, tenant_id: str, agent_id: str, updates: Dict[str, Any], **_kw: Any) -> Dict[str, Any]:
        rec = self.agents[(tenant_id, agent_id)]
        rec.update(updates)
        return rec

    def list_model_configs(self, tenant_id: str) -> List[Dict[str, Any]]:
        return [{"model_id": "openrouter/gpt-4o-mini", "enabled": True, "credential_mode": "CENTRAL"}]

    def query_tenant_usage(self, tenant_id: str) -> Dict[str, Any]:
        return {"total_tokens": 0, "total_cost_usd": 0.0}

    def list_tool_executions(self, tenant_id: str, status_filter: Optional[str] = None) -> List[Dict[str, Any]]:
        items = [v for (t, _), v in self.executions.items() if t == tenant_id]
        if status_filter:
            items = [i for i in items if i.get("status") == status_filter]
        return items

    def approve_tool_execution(self, *, tenant_id: str, tool_execution_id: str, **_kw: Any) -> Dict[str, Any]:
        rec = self.executions[(tenant_id, tool_execution_id)]
        rec["status"] = "PENDING"
        return rec

    def reject_tool_execution(self, *, tenant_id: str, tool_execution_id: str, reason: str = "", **_kw: Any) -> Dict[str, Any]:
        rec = self.executions[(tenant_id, tool_execution_id)]
        rec["status"] = "REJECTED"
        rec["rejection_reason"] = reason
        return rec

    def reserve_agent_session(self, *, tenant_id: str, agent_id: str, session_id: str, **_kw: Any) -> Dict[str, Any]:
        rec = {"tenant_id": tenant_id, "agent_id": agent_id, "session_id": session_id, "lifecycle_state": "ACTIVE"}
        self.sessions[(tenant_id, session_id)] = rec
        return rec

    def activate_agent_session(self, *, tenant_id: str, session_id: str, **_kw: Any) -> Dict[str, Any]:
        return self.sessions[(tenant_id, session_id)]

    def append_voice_event(self, *, tenant_id: str, session_id: str, event_type: str, payload: Dict[str, Any], **_kw: Any) -> None:
        self.events.setdefault((tenant_id, session_id), []).append({"event_type": event_type, "payload": payload})


def _make_token(secret: str, tenant_id: str, perms: List[str]) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": f"user-{tenant_id}",
            "tenant_id": tenant_id,
            "permissions": perms,
            "iat": now,
            "exp": now + 300,
            "jti": str(uuid.uuid4()),
            "iss": "nexus-test",
            "aud": "nexus-api",
        },
        secret,
        algorithm="HS256",
    )


def test_platform_ui_routes_and_eleven_sections_served() -> None:
    secret = "platform-ui-signing-key-material-32-bytes-min!!"
    auth = PrincipalAuthenticator(signing_key=secret, issuer="nexus-test", audience="nexus-api")
    app = create_control_plane_app(
        deps=ControlPlaneDependencies(strict_mode=False, authenticator=auth, model_repo=_PlatformStubRepo()),
        strict_startup=False,
    )
    client = TestClient(app)

    html_resp = client.get("/platform")
    assert html_resp.status_code == 200
    for sec in (
        "sec-overview",
        "sec-agents",
        "sec-workspace",
        "sec-workflows",
        "sec-voice",
        "sec-media",
        "sec-assets",
        "sec-mcp",
        "sec-approvals",
        "sec-usage",
        "sec-access",
    ):
        assert sec in html_resp.text

    assert client.get("/platform.css").status_code == 200
    assert client.get("/platform.js").status_code == 200
    assert client.get("/agents").status_code == 200


def test_media_mcp_and_n8n_endpoints_tenant_isolation_and_honesty() -> None:
    secret = "platform-api-signing-key-material-32-bytes-min!"
    auth = PrincipalAuthenticator(signing_key=secret, issuer="nexus-test", audience="nexus-api")
    repo = _PlatformStubRepo()
    repo.create_agent(
        "tenant-a",
        {
            "agent_id": "wf-agent",
            "name": "WF Agent",
            "model_id": "openrouter/gpt-4o-mini",
            "n8n_workflows": ["invoice-sync"],
        },
    )
    app = create_control_plane_app(
        deps=ControlPlaneDependencies(strict_mode=False, authenticator=auth, model_repo=repo),
        strict_startup=False,
    )
    client = TestClient(app)
    tok_a = _make_token(secret, "tenant-a", ["agent:read", "agent:write"])
    tok_b = _make_token(secret, "tenant-b", ["agent:read", "agent:write"])
    h_a = {"Authorization": f"Bearer {tok_a}"}
    h_b = {"Authorization": f"Bearer {tok_b}"}

    # Unauthenticated -> 401
    assert client.get("/api/v1/media/capabilities").status_code == 401

    # Honest capability probe (never claims external video worker is configured)
    caps = client.get("/api/v1/media/capabilities", headers=h_a)
    assert caps.status_code == 200
    assert caps.json()["external_video_worker_configured"] is False

    # Media job requires approval by default and is tenant-isolated
    job_resp = client.post(
        "/api/v1/media/jobs",
        headers=h_a,
        json={
            "capability": "script_to_video",
            "title": "Demo Clip",
            "prompt_or_script": "Scene 1: Nexus overview.",
            "approved": False,
        },
    )
    assert job_resp.status_code == 200
    assert job_resp.json()["job"]["status"] == "AWAITING_APPROVAL"
    assert len(client.get("/api/v1/media/jobs", headers=h_a).json()["jobs"]) == 1
    assert len(client.get("/api/v1/media/jobs", headers=h_b).json()["jobs"]) == 0

    # MCP & n8n endpoints
    mcp_resp = client.get("/api/v1/mcp/servers", headers=h_a)
    assert mcp_resp.status_code == 200
    assert mcp_resp.json()["bridge_configured"] is False

    n8n_a = client.get("/api/v1/n8n/status", headers=h_a).json()
    n8n_b = client.get("/api/v1/n8n/status", headers=h_b).json()
    assert n8n_a["pilot_policy"] == "EXCLUDED_PENDING_LEGAL_REVIEW"
    assert len(n8n_a["agent_workflows"]) == 1
    assert len(n8n_b["agent_workflows"]) == 0


def test_platform_workflows_agents_chat_approvals_and_usage() -> None:
    secret = "platform-workflow-signing-key-32-bytes-minimum!!"
    auth = PrincipalAuthenticator(signing_key=secret, issuer="nexus-test", audience="nexus-api")
    repo = _PlatformStubRepo()
    repo.executions[("tenant-a", "te-1")] = {"tool_execution_id": "te-1", "tool_name": "send_email", "status": "PENDING_APPROVAL"}
    repo.executions[("tenant-a", "te-unk")] = {"tool_execution_id": "te-unk", "tool_name": "wire", "status": "UNKNOWN"}

    app = create_control_plane_app(
        deps=ControlPlaneDependencies(strict_mode=False, authenticator=auth, model_repo=repo),
        strict_startup=False,
    )
    client = TestClient(app)
    tok = _make_token(
        secret,
        "tenant-a",
        ["agent:read", "agent:write", "model:read", "tool:read", "tool:approve", "usage:read", "voice:read"],
    )
    h = {"Authorization": f"Bearer {tok}"}

    # 1. Overview, whoami, models, usage, voice
    assert client.get("/api/v1/ops/summary", headers=h).status_code == 200
    assert client.get("/api/v1/runtime/whoami", headers=h).json()["tenant_id"] == "tenant-a"
    assert len(client.get("/api/v1/models", headers=h).json()["models"]) == 1
    assert client.get("/api/v1/usage", headers=h).status_code == 200
    assert client.get("/api/v1/voice/sessions", headers=h).status_code == 200

    # 2. Agent creation, disable/enable, library import & activation
    assert client.post(
        "/api/v1/agents",
        headers=h,
        json={
            "agent_id": "builder-1",
            "name": "Builder",
            "model_id": "openrouter/gpt-4o-mini",
            "credential_mode": "CENTRAL",
            "system_prompt": "Help.",
            "enabled": True,
        },
    ).status_code == 200
    assert client.post("/api/v1/agents/builder-1/disable", headers=h, json={}).json()["agent"]["enabled"] is False
    assert client.post("/api/v1/agents/builder-1/enable", headers=h, json={}).json()["agent"]["enabled"] is True

    assert client.post(
        "/api/v1/agents/library/import",
        headers=h,
        json={"definitions": [{"id": "lib-spec", "name": "Lib Spec", "system_prompt": "Spec prompt."}]},
    ).status_code == 200
    assert client.post(
        "/api/v1/agents/library/lib-spec/activate",
        headers=h,
        json={"model_id": "openrouter/gpt-4o-mini", "credential_mode": "CENTRAL"},
    ).json()["agent"]["enabled"] is True

    # 3. Chat session creation
    sess_resp = client.post("/api/v1/text/sessions", headers=h, json={"agent_id": "builder-1"})
    assert sess_resp.status_code == 200
    assert sess_resp.json()["session"]["agent_id"] == "builder-1"

    # 4. Approvals & UNKNOWN filtering
    assert len(client.get("/api/v1/approvals?status=PENDING_APPROVAL", headers=h).json()["approvals"]) == 1
    assert len(client.get("/api/v1/approvals?status=UNKNOWN", headers=h).json()["approvals"]) == 1
    assert client.post("/api/v1/tools/te-1/approve", headers=h, json={}).json()["execution"]["status"] == "PENDING"
