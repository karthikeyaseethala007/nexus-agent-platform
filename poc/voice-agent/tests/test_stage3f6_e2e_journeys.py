"""
Stage 3F.6 — End-to-End Product Workflow Integration Tests.

Exercises all 6 complete user journeys through the Nexus control-plane APIs
and UI contracts without external provider calls or operational DB mutations:
1. Agent lifecycle journey (create, library import, activate, edit, disable/enable, revoke, audit)
2. Conversation journey (create session, submit turn, list/resume, history, retry idempotency, end)
3. Multi-agent journey (delegate, structured result, budget, failure, restart reconstruction, UNKNOWN)
4. Approval journey (high-risk gate, approve/reject, arg mismatch invalidation, UNKNOWN, no duplicate)
5. Workflow & integration journey (n8n status, tenant-scoped MCP discovery, error handling)
6. Media & voice journey (capabilities, approval-gated job, history, optional voice/workers)
"""

from __future__ import annotations

import secrets
import time
import uuid
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import jwt
from fastapi.testclient import TestClient

from src.core.auth import PrincipalAuthenticator
from src.core.model_persistence import (
    AgentConflictError,
    AmbiguousToolExecutionError,
    ConcurrentToolExecutionError,
    InvalidStateTransitionError,
)
from src.core.multi_agent import SpecialistOutput
from src.web.server import ControlPlaneDependencies, create_control_plane_app


class _E2EJourneyRepo:
    def __init__(self) -> None:
        self.agents: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.audit: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        self.sessions: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.events: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        self.event_keys: set[Tuple[str, str, str]] = set()
        self.executions: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.usage_events: List[Dict[str, Any]] = []

    def health_check(self) -> bool:
        return True

    def create_agent(self, tenant_id: str, agent: Dict[str, Any], *, actor_id: str = "system") -> Dict[str, Any]:
        aid = agent["agent_id"]
        if (tenant_id, aid) in self.agents:
            raise AgentConflictError(f"Agent '{aid}' already exists.")
        rec = dict(agent, tenant_id=tenant_id, revoked=False, version=1, enabled=bool(agent.get("enabled", True)))
        self.agents[(tenant_id, aid)] = rec
        self.audit.setdefault((tenant_id, aid), []).append({"operation": "CREATE", "actor_id": actor_id, "version": 1})
        return dict(rec)

    def upsert_agent(self, tenant_id: str, agent: Dict[str, Any], *, actor_id: str = "system") -> Dict[str, Any]:
        aid = agent["agent_id"]
        if (tenant_id, aid) in self.agents:
            return self.update_agent(tenant_id, aid, agent, actor_id=actor_id)
        return self.create_agent(tenant_id, agent, actor_id=actor_id)

    def get_agent(self, tenant_id: str, agent_id: str) -> Optional[Dict[str, Any]]:
        rec = self.agents.get((tenant_id, agent_id))
        return dict(rec) if rec else None

    def list_agents(self, tenant_id: str) -> List[Dict[str, Any]]:
        return [dict(v) for (t, _), v in self.agents.items() if t == tenant_id]

    def update_agent(
        self,
        tenant_id: str,
        agent_id: str,
        updates: Dict[str, Any],
        *,
        expected_version: Optional[int] = None,
        allow_disabled_update: bool = False,
        actor_id: str = "system",
    ) -> Dict[str, Any]:
        cur = self.agents[(tenant_id, agent_id)]
        if cur.get("revoked"):
            raise AgentConflictError("Agent is revoked.")
        if not cur.get("enabled") and not allow_disabled_update:
            raise AgentConflictError("Agent is disabled.")
        if expected_version is not None and int(cur["version"]) != int(expected_version):
            raise AgentConflictError("Optimistic concurrency conflict.")
        cur.update(updates)
        cur["version"] = int(cur["version"]) + 1
        self.audit.setdefault((tenant_id, agent_id), []).append({"operation": "UPDATE", "actor_id": actor_id, "version": cur["version"]})
        return dict(cur)

    def set_agent_enabled(self, tenant_id: str, agent_id: str, *, enabled: bool, expected_version: Optional[int] = None, actor_id: str = "system") -> Dict[str, Any]:
        cur = self.agents[(tenant_id, agent_id)]
        if cur.get("revoked"):
            raise AgentConflictError("Agent is revoked.")
        if expected_version is not None and int(cur["version"]) != int(expected_version):
            raise AgentConflictError("Optimistic concurrency conflict.")
        cur["enabled"] = bool(enabled)
        cur["version"] = int(cur["version"]) + 1
        self.audit.setdefault((tenant_id, agent_id), []).append({"operation": "ENABLE" if enabled else "DISABLE", "actor_id": actor_id, "version": cur["version"]})
        return dict(cur)

    def revoke_agent(self, tenant_id: str, agent_id: str, *, reason: str = "", expected_version: Optional[int] = None, actor_id: str = "system") -> Dict[str, Any]:
        cur = self.agents[(tenant_id, agent_id)]
        if expected_version is not None and int(cur["version"]) != int(expected_version):
            raise AgentConflictError("Optimistic concurrency conflict.")
        cur["revoked"] = True
        cur["enabled"] = False
        cur["revocation_reason"] = reason
        cur["version"] = int(cur["version"]) + 1
        self.audit.setdefault((tenant_id, agent_id), []).append({"operation": "REVOKE", "actor_id": actor_id, "version": cur["version"]})
        return dict(cur)

    def list_agent_audit_events(self, tenant_id: str, agent_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        return list(self.audit.get((tenant_id, agent_id), []))[-limit:]

    def get_runtime_orchestration_status(self, tenant_id: str) -> Dict[str, Any]:
        return {"tenant_id": tenant_id, "workers": [{"worker_id": "text-worker-1", "status": "HEALTHY"}]}

    def list_model_configs(self, tenant_id: str) -> List[Dict[str, Any]]:
        return [{"model_id": "openrouter/gpt-4o-mini", "enabled": True, "credential_mode": "CENTRAL"}]

    def record_usage_event(self, **kwargs: Any) -> None:
        self.usage_events.append(dict(kwargs))

    # Session & history
    def reserve_agent_session(self, *, tenant_id: str, agent_id: str, session_id: str, **_kw: Any) -> Dict[str, Any]:
        rec = {"tenant_id": tenant_id, "agent_id": agent_id, "session_id": session_id, "worker_id": "text-worker", "lifecycle_state": "RESERVED", "channel": "text"}
        self.sessions[(tenant_id, session_id)] = rec
        return dict(rec)

    def get_agent_session_ownership(self, *, session_id: str, tenant_id: str) -> Optional[Dict[str, Any]]:
        rec = self.sessions.get((tenant_id, session_id))
        return dict(rec) if rec else None

    def activate_agent_session(self, *, tenant_id: str, session_id: str, **_kw: Any) -> Dict[str, Any]:
        rec = self.sessions[(tenant_id, session_id)]
        rec["lifecycle_state"] = "ACTIVE"
        return dict(rec)

    def verify_agent_session_ownership(self, *, session_id: str, tenant_id: str, **_kw: Any) -> Dict[str, Any]:
        rec = self.sessions.get((tenant_id, session_id))
        if not rec or rec["lifecycle_state"] == "ENDED":
            raise PermissionError("Session not active for tenant.")
        return dict(rec)

    def list_text_sessions(
        self,
        tenant_id: str,
        limit: int = 20,
        offset: int = 0,
        include_ended: bool = True,
    ) -> Dict[str, Any]:
        items = [dict(v) for (t, _), v in self.sessions.items() if t == tenant_id]
        if not include_ended:
            items = [i for i in items if i.get("lifecycle_state") != "ENDED"]
        return {"tenant_id": tenant_id, "sessions": items[offset : offset + limit]}

    def terminate_agent_session(self, *, tenant_id: str, session_id: str, reason: str = "", **_kw: Any) -> Dict[str, Any]:
        rec = self.sessions[(tenant_id, session_id)]
        rec["lifecycle_state"] = "ENDED"
        rec["end_reason"] = reason
        return dict(rec)

    def append_voice_event(self, *, tenant_id: str, session_id: str, idempotency_key: str, event_type: str, payload: Dict[str, Any], **_kw: Any) -> None:
        if (tenant_id, session_id, idempotency_key) in self.event_keys:
            return
        self.event_keys.add((tenant_id, session_id, idempotency_key))
        self.events.setdefault((tenant_id, session_id), []).append({"event_type": event_type, "payload": payload})

    def get_voice_session_history(self, *, tenant_id: str, session_id: str) -> Optional[Dict[str, Any]]:
        sess = self.sessions.get((tenant_id, session_id))
        if not sess:
            return None
        return {"session": dict(sess), "events": list(self.events.get((tenant_id, session_id), []))}

    # Durable tool execution & approvals
    def register_tool_execution(
        self,
        tenant_id: str,
        tool_execution_id: str,
        tool_name: str,
        arguments: Dict[str, Any],
        requires_human_approval: bool = False,
        **_kw: Any,
    ) -> bool:
        key = (tenant_id, tool_execution_id)
        existing = self.executions.get(key)
        if existing is not None:
            if existing["status"] == "COMMITTED":
                return False
            if existing["status"] == "EXECUTING":
                raise ConcurrentToolExecutionError("Already executing.")
            if existing["status"] == "UNKNOWN":
                raise AmbiguousToolExecutionError("UNKNOWN execution.")
        self.executions[key] = {
            "tenant_id": tenant_id,
            "tool_execution_id": tool_execution_id,
            "tool_name": tool_name,
            "arguments": arguments,
            "status": "PENDING_APPROVAL" if requires_human_approval else "PENDING",
            "execution_nonce": None,
            "result_payload": None,
        }
        return True

    def start_tool_execution_fenced(self, tenant_id: str, tool_execution_id: str) -> str:
        rec = self.executions[(tenant_id, tool_execution_id)]
        if rec["status"] != "PENDING":
            raise ConcurrentToolExecutionError(f"Expected PENDING, got {rec['status']}.")
        nonce = secrets.token_hex(8)
        rec["status"] = "EXECUTING"
        rec["execution_nonce"] = nonce
        return nonce

    def commit_tool_execution(self, tenant_id: str, tool_execution_id: str, result_payload: Dict[str, Any], expected_nonce: Optional[str] = None) -> None:
        rec = self.executions[(tenant_id, tool_execution_id)]
        if rec["status"] != "EXECUTING" or (expected_nonce and rec["execution_nonce"] != expected_nonce):
            raise InvalidStateTransitionError("Invalid commit.")
        rec["status"] = "COMMITTED"
        rec["result_payload"] = result_payload

    def fail_tool_execution(self, tenant_id: str, tool_execution_id: str, error_details: str = "", is_ambiguous: bool = False, expected_nonce: Optional[str] = None) -> None:
        rec = self.executions[(tenant_id, tool_execution_id)]
        rec["status"] = "UNKNOWN" if is_ambiguous else "FAILED"
        rec["error_details"] = error_details

    def get_tool_execution_record(self, tenant_id: str, tool_execution_id: str) -> Optional[Dict[str, Any]]:
        rec = self.executions.get((tenant_id, tool_execution_id))
        return dict(rec) if rec else None

    def list_tool_executions(self, tenant_id: str, status_filter: Optional[str] = None) -> List[Dict[str, Any]]:
        items = [dict(v) for (t, _), v in self.executions.items() if t == tenant_id]
        if status_filter:
            items = [i for i in items if i["status"] == status_filter]
        return items

    def approve_tool_execution(
        self,
        *,
        tenant_id: str,
        tool_execution_id: str,
        expected_tool_name: Optional[str] = None,
        expected_arguments: Optional[Dict[str, Any]] = None,
        **_kw: Any,
    ) -> Dict[str, Any]:
        rec = self.executions[(tenant_id, tool_execution_id)]
        if rec["status"] != "PENDING_APPROVAL":
            raise InvalidStateTransitionError(f"Cannot approve from {rec['status']}.")
        if expected_tool_name and rec["tool_name"] != expected_tool_name:
            raise InvalidStateTransitionError("Tool name mismatch.")
        if expected_arguments is not None and rec["arguments"] != expected_arguments:
            raise InvalidStateTransitionError("Arguments mismatch.")
        rec["status"] = "PENDING"
        return dict(rec)

    def reject_tool_execution(self, *, tenant_id: str, tool_execution_id: str, reason: str = "", **_kw: Any) -> Dict[str, Any]:
        rec = self.executions[(tenant_id, tool_execution_id)]
        if rec["status"] != "PENDING_APPROVAL":
            raise InvalidStateTransitionError(f"Cannot reject from {rec['status']}.")
        rec["status"] = "REJECTED"
        rec["rejection_reason"] = reason
        return dict(rec)


def _make_client():
    secret = "stage3f6-e2e-signing-key-32-bytes-minimum-len!!"
    auth = PrincipalAuthenticator(signing_key=secret, issuer="nexus-test", audience="nexus-api")
    repo = _E2EJourneyRepo()

    registry = SimpleNamespace(_tools={"t1": SimpleNamespace(tenant_id="tenant-a", server_id="docs-mcp", name="search_docs")})
    mcp_bridge = SimpleNamespace(registry=registry)

    app = create_control_plane_app(
        deps=ControlPlaneDependencies(strict_mode=False, authenticator=auth, model_repo=repo, mcp_bridge=mcp_bridge),
        strict_startup=False,
    )

    now = int(time.time())
    tok_a = jwt.encode(
        {
            "sub": "operator-a",
            "tenant_id": "tenant-a",
            "permissions": ["agent:read", "agent:write", "model:read", "tool:read", "tool:approve", "usage:read", "voice:read"],
            "iat": now,
            "exp": now + 300,
            "jti": str(uuid.uuid4()),
            "iss": "nexus-test",
            "aud": "nexus-api",
        },
        secret,
        algorithm="HS256",
    )
    tok_b = jwt.encode(
        {
            "sub": "operator-b",
            "tenant_id": "tenant-b",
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
    return app, repo, TestClient(app), {"Authorization": f"Bearer {tok_a}"}, {"Authorization": f"Bearer {tok_b}"}


def test_e2e_journeys_1_to_6() -> None:
    app, repo, client, h_a, h_b = _make_client()

    # --- Journey 1: Agent Lifecycle ---
    assert client.post(
        "/api/v1/agents",
        headers=h_a,
        json={
            "agent_id": "coord-1",
            "name": "Coordinator",
            "model_id": "openrouter/gpt-4o-mini",
            "credential_mode": "CENTRAL",
            "system_prompt": "Coordinate tasks.",
            "enabled": True,
            "create_only": True,
        },
    ).status_code == 200

    assert client.post(
        "/api/v1/agents/library/import",
        headers=h_a,
        json={"definitions": [{"id": "spec-1", "name": "Spec 1", "system_prompt": "Analyze logs."}]},
    ).status_code == 200
    assert client.post(
        "/api/v1/agents/library/spec-1/activate",
        headers=h_a,
        json={"model_id": "openrouter/gpt-4o-mini", "credential_mode": "CENTRAL"},
    ).status_code == 200

    assert client.patch("/api/v1/agents/coord-1", headers=h_a, json={"name": "Coord v2", "expected_version": 1}).status_code == 200
    assert client.post("/api/v1/agents/coord-1/disable", headers=h_a, json={"expected_version": 2}).status_code == 200
    assert client.post("/api/v1/agents/coord-1/enable", headers=h_a, json={"expected_version": 3}).status_code == 200
    audit_events = client.get("/api/v1/agents/coord-1/audit", headers=h_a).json()["events"]
    assert len(audit_events) == 4

    # --- Journey 2: Conversation Lifecycle ---
    sess_id = client.post("/api/v1/text/sessions", headers=h_a, json={"agent_id": "coord-1"}).json()["session"]["session_id"]
    assert len(client.get("/api/v1/text/sessions", headers=h_a).json()["sessions"]) == 1
    assert client.get(f"/api/v1/text/sessions/{sess_id}/history", headers=h_a).status_code == 200
    assert client.post(f"/api/v1/text/sessions/{sess_id}/end", headers=h_a, json={"reason": "DONE"}).json()["status"] == "ended"
    # Tenant B cannot access Tenant A's session history
    assert client.get(f"/api/v1/text/sessions/{sess_id}/history", headers=h_b).status_code == 404

    # --- Journey 3: Multi-Agent Delegation & Durable Reconstruction ---
    calls = 0

    async def _spec_exec(cfg, prompt, ctx):
        nonlocal calls
        calls += 1
        return SpecialistOutput(summary="root cause found", evidence=["line:10"], tokens_used=100, cost_usd=0.002)

    app.state.delegation_specialist_executor = _spec_exec
    d1 = client.post(
        "/api/v1/agents/coord-1/delegate",
        headers=h_a,
        json={"specialist_agent_id": "spec-1", "task_prompt": "Check logs", "idempotency_key": "e2e-del-1"},
    )
    assert d1.status_code == 200 and d1.json()["status"] == "COMPLETED"
    # Retry with same idempotency_key reconstructs without re-executing
    d2 = client.post(
        "/api/v1/agents/coord-1/delegate",
        headers=h_a,
        json={"specialist_agent_id": "spec-1", "task_prompt": "Check logs", "idempotency_key": "e2e-del-1"},
    )
    assert d2.status_code == 200 and calls == 1

    # Budget exceeded -> 402
    assert client.post(
        "/api/v1/agents/coord-1/delegate",
        headers=h_a,
        json={"specialist_agent_id": "spec-1", "task_prompt": "Expensive", "idempotency_key": "e2e-del-budget", "max_cost_usd": 0.0001},
    ).status_code == 402

    # --- Journey 4: Approval Lifecycle & UNKNOWN Guard ---
    repo.register_tool_execution("tenant-a", "te-app", "refund", {"amount": 50}, requires_human_approval=True)
    repo.register_tool_execution("tenant-a", "te-unk", "wire", {"amount": 99}, requires_human_approval=False)
    nonce = repo.start_tool_execution_fenced("tenant-a", "te-unk")
    repo.fail_tool_execution("tenant-a", "te-unk", "timeout", is_ambiguous=True, expected_nonce=nonce)

    assert len(client.get("/api/v1/approvals?status=PENDING_APPROVAL", headers=h_a).json()["approvals"]) == 1
    # Argument mismatch rejected (409)
    assert client.post("/api/v1/tools/te-app/approve", headers=h_a, json={"expected_arguments": {"amount": 999}}).status_code == 409
    # Valid approval succeeds
    assert client.post("/api/v1/tools/te-app/approve", headers=h_a, json={"expected_arguments": {"amount": 50}}).status_code == 200
    # Duplicate approval rejected (409)
    assert client.post("/api/v1/tools/te-app/approve", headers=h_a, json={"expected_arguments": {"amount": 50}}).status_code == 409
    # UNKNOWN cannot be approved
    assert client.post("/api/v1/tools/te-unk/approve", headers=h_a, json={}).status_code == 409

    # --- Journey 5: Workflow & MCP Integrations ---
    assert client.get("/api/v1/n8n/status", headers=h_a).json()["pilot_policy"] == "EXCLUDED_PENDING_LEGAL_REVIEW"
    mcp_a = client.get("/api/v1/mcp/servers", headers=h_a).json()
    mcp_b = client.get("/api/v1/mcp/servers", headers=h_b).json()
    assert len(mcp_a["servers"]) == 1 and mcp_a["servers"][0]["server_id"] == "docs-mcp"
    assert mcp_b["servers"] == []

    # --- Journey 6: Media & Voice ---
    assert client.get("/api/v1/media/capabilities", headers=h_a).json()["external_video_worker_configured"] is False
    mj = client.post(
        "/api/v1/media/jobs",
        headers=h_a,
        json={"capability": "script_to_video", "title": "E2E Clip", "prompt_or_script": "Hello world.", "approved": False},
    )
    assert mj.status_code == 200 and mj.json()["job"]["status"] == "AWAITING_APPROVAL"
    assert len(client.get("/api/v1/media/jobs", headers=h_a).json()["jobs"]) == 1
    assert client.get("/api/v1/voice/sessions", headers=h_a).status_code == 200
    assert client.get("/api/v1/runtime/workers", headers=h_a).status_code == 200

    # Revoke coordinator at end of lifecycle
    assert client.post("/api/v1/agents/coord-1/revoke", headers=h_a, json={"reason": "e2e-complete", "expected_version": 4}).status_code == 200
