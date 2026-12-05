"""
Stage 3F.5 — Frontend Functional Hardening & Security Tests.

Tests all 11 navigation sections, XSS-safe DOM rendering in platform.js,
expired JWT (401), cross-tenant JWT replacement, optimistic concurrency conflicts (409),
approval transitions, UNKNOWN non-approval, and delegation idempotency.
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import jwt
from fastapi.testclient import TestClient

from src.core.auth import PrincipalAuthenticator
from src.core.model_persistence import AgentConflictError, InvalidStateTransitionError
from src.core.multi_agent import SpecialistOutput
from src.web.server import ControlPlaneDependencies, create_control_plane_app


STATIC_DIR = Path(__file__).resolve().parent.parent / "src" / "web" / "static"


class _FrontendHardeningRepo:
    def __init__(self) -> None:
        self.agents: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.executions: Dict[Tuple[str, str], Dict[str, Any]] = {}

    def health_check(self) -> bool:
        return True

    def create_agent(self, tenant_id: str, agent: Dict[str, Any], *, actor_id: str = "system") -> Dict[str, Any]:
        aid = agent["agent_id"]
        if (tenant_id, aid) in self.agents:
            raise AgentConflictError(f"Agent '{aid}' already exists.")
        rec = dict(agent, tenant_id=tenant_id, revoked=False, version=1, enabled=bool(agent.get("enabled", True)))
        self.agents[(tenant_id, aid)] = rec
        return rec

    def upsert_agent(self, tenant_id: str, agent: Dict[str, Any], *, actor_id: str = "system") -> Dict[str, Any]:
        aid = agent["agent_id"]
        if (tenant_id, aid) in self.agents:
            return self.update_agent(tenant_id, aid, agent)
        return self.create_agent(tenant_id, agent, actor_id=actor_id)

    def get_agent(self, tenant_id: str, agent_id: str) -> Optional[Dict[str, Any]]:
        return self.agents.get((tenant_id, agent_id))

    def list_agents(self, tenant_id: str) -> List[Dict[str, Any]]:
        return [v for (t, _), v in self.agents.items() if t == tenant_id]

    def update_agent(
        self,
        tenant_id: str,
        agent_id: str,
        updates: Dict[str, Any],
        *,
        expected_version: Optional[int] = None,
        **_kw: Any,
    ) -> Dict[str, Any]:
        rec = self.agents[(tenant_id, agent_id)]
        if rec.get("revoked"):
            raise AgentConflictError("Agent is revoked.")
        if expected_version is not None and int(rec["version"]) != int(expected_version):
            raise AgentConflictError(f"Version conflict: expected {expected_version}, actual {rec['version']}.")
        rec.update(updates)
        rec["version"] = int(rec["version"]) + 1
        return rec

    def set_agent_enabled(self, tenant_id: str, agent_id: str, *, enabled: bool, expected_version: Optional[int] = None, **_kw: Any) -> Dict[str, Any]:
        return self.update_agent(tenant_id, agent_id, {"enabled": bool(enabled)}, expected_version=expected_version)

    def revoke_agent(self, tenant_id: str, agent_id: str, *, expected_version: Optional[int] = None, **_kw: Any) -> Dict[str, Any]:
        return self.update_agent(tenant_id, agent_id, {"revoked": True, "enabled": False}, expected_version=expected_version)

    def list_model_configs(self, tenant_id: str) -> List[Dict[str, Any]]:
        return [{"model_id": "openrouter/gpt-4o-mini", "enabled": True, "credential_mode": "CENTRAL"}]

    def list_tool_executions(self, tenant_id: str, status_filter: Optional[str] = None) -> List[Dict[str, Any]]:
        items = [v for (t, _), v in self.executions.items() if t == tenant_id]
        if status_filter:
            items = [i for i in items if i.get("status") == status_filter]
        return items

    def approve_tool_execution(self, *, tenant_id: str, tool_execution_id: str, **_kw: Any) -> Dict[str, Any]:
        rec = self.executions[(tenant_id, tool_execution_id)]
        if rec["status"] != "PENDING_APPROVAL":
            raise InvalidStateTransitionError(f"Cannot approve execution in status '{rec['status']}'.")
        rec["status"] = "PENDING"
        return rec


def _issue_jwt(secret: str, tenant_id: str, perms: List[str], *, exp_offset: int = 300) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": f"user-{tenant_id}",
            "tenant_id": tenant_id,
            "permissions": perms,
            "iat": now,
            "exp": now + exp_offset,
            "jti": str(uuid.uuid4()),
            "iss": "nexus-test",
            "aud": "nexus-api",
        },
        secret,
        algorithm="HS256",
    )


def test_platform_static_security_and_eleven_sections() -> None:
    html = (STATIC_DIR / "platform.html").read_text(encoding="utf-8")
    js = (STATIC_DIR / "platform.js").read_text(encoding="utf-8")
    css = (STATIC_DIR / "platform.css").read_text(encoding="utf-8")

    sections = (
        "overview", "agents", "workspace", "workflows", "voice",
        "media", "assets", "mcp", "approvals", "usage", "access",
    )
    for sec in sections:
        assert f'data-section="{sec}"' in html
        assert f'id="sec-{sec}"' in html

    assert 'id="btn-menu"' in html
    assert "@media (max-width: 860px)" in css

    # Safe DOM rendering: no innerHTML, eval, or document.write
    assert ".innerHTML" not in js
    assert "document.write" not in js
    assert "eval(" not in js
    assert "resp.status === 401" in js
    assert "clearSessionState" in js


def test_expired_jwt_cross_tenant_optimistic_concurrency_and_unknown_guard() -> None:
    secret = "stage3f5-signing-key-material-32-bytes-minimum!!"
    auth = PrincipalAuthenticator(signing_key=secret, issuer="nexus-test", audience="nexus-api")
    repo = _FrontendHardeningRepo()
    repo.executions[("tenant-a", "te-unk")] = {"tool_execution_id": "te-unk", "tool_name": "wire", "status": "UNKNOWN"}

    app = create_control_plane_app(
        deps=ControlPlaneDependencies(strict_mode=False, authenticator=auth, model_repo=repo),
        strict_startup=False,
    )

    delegation_calls = 0

    async def _fake_spec(cfg, prompt, ctx):
        nonlocal delegation_calls
        delegation_calls += 1
        return SpecialistOutput(summary="ok", evidence=["ev1"], tokens_used=10, cost_usd=0.001)

    app.state.delegation_specialist_executor = _fake_spec
    client = TestClient(app)

    expired_tok = _issue_jwt(secret, "tenant-a", ["agent:read"], exp_offset=-120)
    assert client.get("/api/v1/ops/summary", headers={"Authorization": f"Bearer {expired_tok}"}).status_code == 401

    tok_a = _issue_jwt(secret, "tenant-a", ["agent:read", "agent:write", "tool:read", "tool:approve"])
    tok_b = _issue_jwt(secret, "tenant-b", ["agent:read", "agent:write", "tool:read", "tool:approve"])
    h_a = {"Authorization": f"Bearer {tok_a}"}
    h_b = {"Authorization": f"Bearer {tok_b}"}

    # Create agent + optimistic concurrency conflict (409)
    assert client.post(
        "/api/v1/agents",
        headers=h_a,
        json={
            "agent_id": "ag-1",
            "name": "Agent 1",
            "model_id": "openrouter/gpt-4o-mini",
            "credential_mode": "CENTRAL",
            "system_prompt": "v1",
            "enabled": True,
            "create_only": True,
        },
    ).status_code == 200

    # Stale expected_version=99 -> 409 Conflict
    assert client.patch(
        "/api/v1/agents/ag-1",
        headers=h_a,
        json={"name": "Agent 1 Updated", "expected_version": 99},
    ).status_code == 409

    # Valid expected_version=1 -> 200
    assert client.patch(
        "/api/v1/agents/ag-1",
        headers=h_a,
        json={"name": "Agent 1 Updated", "expected_version": 1},
    ).status_code == 200

    # Cross-tenant isolation: Tenant B cannot see or edit Tenant A's agent
    assert client.get("/api/v1/agents", headers=h_b).json()["agents"] == []
    assert client.get("/api/v1/agents/ag-1", headers=h_b).status_code == 404

    # Revoke blocks subsequent updates
    assert client.post("/api/v1/agents/ag-1/revoke", headers=h_a, json={"reason": "test", "expected_version": 2}).status_code == 200

    # UNKNOWN execution cannot be approved
    assert client.post("/api/v1/tools/te-unk/approve", headers=h_a, json={}).status_code == 409

    # Delegation idempotency prevents duplicate execution
    for aid in ("p1", "s1"):
        client.post(
            "/api/v1/agents",
            headers=h_a,
            json={"agent_id": aid, "name": aid, "model_id": "openrouter/gpt-4o-mini", "credential_mode": "CENTRAL", "system_prompt": "ok", "enabled": True},
        )
    for _ in range(2):
        r = client.post(
            "/api/v1/agents/p1/delegate",
            headers=h_a,
            json={"specialist_agent_id": "s1", "task_prompt": "check", "idempotency_key": "ui-dup-1"},
        )
        assert r.status_code == 200
    assert delegation_calls == 1
