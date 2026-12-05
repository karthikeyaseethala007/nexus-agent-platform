"""Stage 3H.2 — Unified Conversational Agent Execution & Workflow Integration tests."""

from __future__ import annotations

import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import jwt
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.core.agent_config import AuthorizedAgentConfig, N8NWorkflowPolicy
from src.core.agent_workspace import AgentMemoryStore
from src.core.auth import PrincipalAuthenticator
from src.core.conversational_execution import (
    ConversationalExecutionEngine,
    PlanStatus,
    StepStatus,
    StepType,
)
from src.core.media_workspace import IsolatedMediaCoordinator
from src.tools.mcp_bridge import MCPToolBridge, TenantScopedMCPRegistry
from src.web.server import ControlPlaneDependencies, create_control_plane_app


class DurableRepoFake:
    """In-memory durable repository mimicking PostgresModelRepository contracts."""

    def __init__(self) -> None:
        self.tool_executions: Dict[str, Dict[str, Any]] = {}
        self.agents: Dict[str, Dict[str, Any]] = {}
        self.sessions: Dict[str, Dict[str, Any]] = {}
        self.events: List[Dict[str, Any]] = []

    def health_check(self) -> bool:
        return True

    def _tex_key(self, tenant_id: str, tool_execution_id: str) -> str:
        return f"{tenant_id}::{tool_execution_id}"

    def register_tool_execution(
        self,
        tenant_id: str,
        tool_execution_id: str,
        tool_name: str,
        arguments: Dict[str, Any],
        requires_human_approval: bool = False,
        agent_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        key = self._tex_key(tenant_id, tool_execution_id)
        if key not in self.tool_executions:
            self.tool_executions[key] = {
                "tenant_id": tenant_id,
                "tool_execution_id": tool_execution_id,
                "tool_name": tool_name,
                "arguments": dict(arguments),
                "requires_human_approval": requires_human_approval,
                "agent_id": agent_id,
                "status": "PENDING_APPROVAL" if requires_human_approval else "PENDING",
                "fencing_nonce": None,
                "result_payload": None,
                "error_details": None,
            }
        return self.tool_executions[key]

    def start_tool_execution_fenced(self, tenant_id: str, tool_execution_id: str) -> str:
        rec = self.tool_executions[self._tex_key(tenant_id, tool_execution_id)]
        nonce = f"nonce_{uuid.uuid4().hex[:12]}"
        rec["fencing_nonce"] = nonce
        rec["status"] = "RUNNING"
        return nonce

    def commit_tool_execution(
        self,
        tenant_id: str,
        tool_execution_id: str,
        result_payload: Dict[str, Any],
        expected_nonce: Optional[str] = None,
    ) -> None:
        rec = self.tool_executions[self._tex_key(tenant_id, tool_execution_id)]
        if expected_nonce is not None and rec.get("fencing_nonce") != expected_nonce:
            raise RuntimeError("Fencing nonce mismatch")
        rec["status"] = "COMPLETED"
        rec["result_payload"] = dict(result_payload)

    def fail_tool_execution(
        self,
        tenant_id: str,
        tool_execution_id: str,
        error_details: str,
        is_ambiguous: bool = False,
        expected_nonce: Optional[str] = None,
    ) -> None:
        rec = self.tool_executions[self._tex_key(tenant_id, tool_execution_id)]
        if expected_nonce is not None and rec.get("fencing_nonce") != expected_nonce:
            raise RuntimeError("Fencing nonce mismatch")
        rec["status"] = "UNKNOWN" if is_ambiguous else "FAILED"
        rec["error_details"] = error_details

    def get_tool_execution_record(self, tenant_id: str, tool_execution_id: str) -> Optional[Dict[str, Any]]:
        rec = self.tool_executions.get(self._tex_key(tenant_id, tool_execution_id))
        return dict(rec) if rec else None

    # Agent & memory helpers
    def put_agent(self, tenant_id: str, agent_id: str, voice_config: Optional[Dict[str, Any]] = None) -> None:
        self.agents[f"{tenant_id}::{agent_id}"] = {
            "tenant_id": tenant_id,
            "agent_id": agent_id,
            "name": agent_id,
            "model_id": "openrouter/gpt-4o-mini",
            "credential_mode": "CENTRAL",
            "system_prompt": "Helpful assistant.",
            "enabled": True,
            "revoked": False,
            "status": "active",
            "voice_config": dict(voice_config or {}),
        }

    def list_model_configs(self, tenant_id: str) -> List[Dict[str, Any]]:
        return [{"model_id": "openrouter/gpt-4o-mini", "enabled": True, "credential_mode": "CENTRAL"}]

    def get_agent(self, tenant_id: str, agent_id: str) -> Optional[Dict[str, Any]]:
        rec = self.agents.get(f"{tenant_id}::{agent_id}")
        return dict(rec) if rec else None

    def upsert_agent_memory(self, tenant_id: str, agent_id: str, namespace: str, key: str, value: Any, **kwargs: Any) -> Dict[str, Any]:
        rec = self.agents.setdefault(
            f"{tenant_id}::{agent_id}",
            {"tenant_id": tenant_id, "agent_id": agent_id, "voice_config": {}},
        )
        vc = rec.setdefault("voice_config", {})
        mem = vc.setdefault("agent_memory", {})
        ns = mem.setdefault(namespace, {})
        ns[key] = {"namespace": namespace, "key": key, "value": value}
        return ns[key]

    def get_agent_memory(self, tenant_id: str, agent_id: str, namespace: str, key: str) -> Optional[Dict[str, Any]]:
        rec = self.agents.get(f"{tenant_id}::{agent_id}")
        if not rec:
            return None
        return rec.get("voice_config", {}).get("agent_memory", {}).get(namespace, {}).get(key)

    def list_agent_memory(self, tenant_id: str, agent_id: Optional[str] = None, namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for k, rec in self.agents.items():
            if not k.startswith(f"{tenant_id}::"):
                continue
            if agent_id is not None and rec.get("agent_id") != agent_id:
                continue
            mem = rec.get("voice_config", {}).get("agent_memory", {})
            for ns_name, items in mem.items():
                if namespace is not None and ns_name != namespace:
                    continue
                for item in items.values():
                    out.append(dict(item))
        return out

    def get_agent_session_ownership(self, session_id: str, tenant_id: str) -> Optional[Dict[str, Any]]:
        rec = self.sessions.get(f"{tenant_id}::{session_id}")
        return dict(rec) if rec else None


class FakeOrchestrator:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    async def delegate_task(self, **kwargs: Any) -> Dict[str, Any]:
        self.calls.append(dict(kwargs))
        return {
            "delegation_id": f"del_{uuid.uuid4().hex[:8]}",
            "status": "COMPLETED",
            "output": {"summary": f"Prepared brief for: {kwargs.get('task_prompt', '')[:40]}"},
        }


class FakeN8NBridge:
    def __init__(self) -> None:
        self.triggered: List[Dict[str, Any]] = []

    async def trigger_workflow_async(self, **kwargs: Any) -> Dict[str, Any]:
        self.triggered.append(dict(kwargs))
        return {"status": "accepted", "workflow_id": kwargs["workflow_id"]}


@pytest.mark.asyncio
async def test_lightweight_chat_vs_structured_plan_and_idempotency(tmp_path: Path) -> None:
    repo = DurableRepoFake()
    repo.put_agent("tenant_a", "agent_1")
    memory = AgentMemoryStore(model_repo=repo)
    engine = ConversationalExecutionEngine(model_repo=repo, memory_store=memory)

    # Plain chat stays lightweight
    plain = await engine.analyze_and_plan(
        tenant_id="tenant_a",
        agent_id="agent_1",
        session_id="sess_1",
        user_message="Hello there, how are you today?",
    )
    assert plain["needs_plan"] is False
    assert plain["plan"] is None

    # Complex request produces a structured plan + idempotent replay
    p1 = await engine.analyze_and_plan(
        tenant_id="tenant_a",
        agent_id="agent_1",
        session_id="sess_1",
        user_message="Delegate to a researcher and render a short video clip",
        idempotency_key="idem-plan-1",
    )
    p2 = await engine.analyze_and_plan(
        tenant_id="tenant_a",
        agent_id="agent_1",
        session_id="sess_1",
        user_message="Delegate to a researcher and render a short video clip",
        idempotency_key="idem-plan-1",
    )
    assert p1["needs_plan"] is True
    assert p1["idempotent_replay"] is False
    assert p2["idempotent_replay"] is True
    assert p1["plan"]["plan_id"] == p2["plan"]["plan_id"]
    assert p1["plan"]["status"] == PlanStatus.AWAITING_APPROVAL.value


@pytest.mark.asyncio
async def test_dependency_execution_approval_media_and_restart_resume(tmp_path: Path) -> None:
    repo = DurableRepoFake()
    repo.put_agent("tenant_a", "agent_1")
    memory = AgentMemoryStore(model_repo=repo)
    registry = TenantScopedMCPRegistry()
    registry.register_server_tools(
        tenant_id="tenant_a",
        server_id="srv_utils",
        tools={
            "echo_note": {
                "description": "Echo structured note",
                "risk_level": "read_only",
                "handler": lambda note="": {"echoed": note},
            }
        },
    )
    mcp_bridge = MCPToolBridge(registry=registry, enabled_tools={"echo_note"})
    media_coord = IsolatedMediaCoordinator(model_repo=repo)
    orch = FakeOrchestrator()

    engine = ConversationalExecutionEngine(
        model_repo=repo,
        mcp_bridge=mcp_bridge,
        media_coordinator=media_coord,
        multi_agent_orchestrator=orch,
        memory_store=memory,
    )

    has_ffmpeg = shutil.which("ffmpeg") is not None
    created = await engine.analyze_and_plan(
        tenant_id="tenant_a",
        agent_id="agent_1",
        session_id="sess_media",
        user_message="Research, remember, and render a media clip",
        explicit_steps=[
            {
                "step_id": "s_mem",
                "step_type": StepType.MEMORY_OP.value,
                "title": "Store topic",
                "params": {"op": "put", "namespace": "notes", "key": "topic", "value": {"text": "Nexus launch"}},
            },
            {
                "step_id": "s_del",
                "step_type": StepType.DELEGATE_AGENT.value,
                "title": "Delegate script prep",
                "depends_on": ["s_mem"],
                "params": {"specialist_role": "scriptwriter", "task_prompt": "Write 1-line intro"},
                "estimated_cost_usd": 0.02,
            },
            {
                "step_id": "s_mcp",
                "step_type": StepType.MCP_TOOL.value,
                "title": "Echo summary via MCP",
                "depends_on": ["s_del"],
                "params": {"tool_name": "echo_note", "arguments": {"note": "$step.s_del.output.summary"}},
            },
            {
                "step_id": "s_media",
                "step_type": StepType.MEDIA_WORKFLOW.value,
                "title": "Render media project",
                "depends_on": ["s_mcp"],
                "estimated_cost_usd": 0.05,
                "params": {
                    "title": "Stage 3H.2 Clip",
                    "description": "Automated conversational render",
                    "scenes": [{"scene_id": "sc1", "title": "Intro", "prompt": "Blue sky", "duration_seconds": 1.0}],
                    "execute_render": has_ffmpeg,
                },
            },
        ],
    )
    plan_id = created["plan"]["plan_id"]

    # Unapproved execution stays AWAITING_APPROVAL
    blocked = await engine.execute_plan(tenant_id="tenant_a", plan_id=plan_id)
    assert blocked.status == PlanStatus.AWAITING_APPROVAL.value
    assert len(orch.calls) == 0

    # Simulate process restart: new engine instance with empty in-memory cache
    restarted_engine = ConversationalExecutionEngine(
        model_repo=repo,
        mcp_bridge=mcp_bridge,
        media_coordinator=media_coord,
        multi_agent_orchestrator=orch,
        memory_store=memory,
    )
    resumed = await restarted_engine.resume_or_get_plan("tenant_a", plan_id)
    assert resumed is not None
    assert resumed.plan_id == plan_id

    session_plans = await restarted_engine.list_session_plans("tenant_a", "sess_media")
    assert any(p["plan_id"] == plan_id for p in session_plans)

    # Approve and execute
    await restarted_engine.approve_plan(tenant_id="tenant_a", plan_id=plan_id, approved_by="user_1")
    completed = await restarted_engine.execute_plan(tenant_id="tenant_a", plan_id=plan_id)
    assert completed.status == PlanStatus.COMPLETED.value, f"Plan failed: {completed.error}"
    assert all(s.status == StepStatus.COMPLETED.value for s in completed.steps)
    echo_payload = completed.steps[2].result.get("result") or completed.steps[2].result.get("data")
    assert echo_payload["echoed"].startswith("Prepared brief for:")
    assert completed.steps[3].result["project"]["project_id"].startswith("mproj_")


@pytest.mark.asyncio
async def test_unknown_no_redispatch_cost_limit_n8n_policy_and_tenant_isolation() -> None:
    repo = DurableRepoFake()
    repo.put_agent("tenant_a", "agent_1")
    memory = AgentMemoryStore(model_repo=repo)
    registry = TenantScopedMCPRegistry()
    registry.register_server_tools(
        tenant_id="tenant_a",
        server_id="srv_ambig",
        tools={
            "ambig_tool": {
                "description": "Simulates timeout/UNKNOWN",
                "handler": lambda: {"status": "unknown_reconciliation_required", "reconciliation_required": True, "message": "Timed out"},
            }
        },
    )
    mcp_bridge = MCPToolBridge(registry=registry, enabled_tools={"echo_note"})
    n8n = FakeN8NBridge()
    engine = ConversationalExecutionEngine(model_repo=repo, mcp_bridge=mcp_bridge, memory_store=memory, n8n_bridge=n8n)

    # 1. Cost limit enforcement
    with pytest.raises(ValueError, match="exceeds configured limit"):
        await engine.analyze_and_plan(
            tenant_id="tenant_a",
            agent_id="agent_1",
            session_id="s_cost",
            user_message="Run expensive step",
            cost_limit_usd=0.01,
            explicit_steps=[{"step_id": "s1", "step_type": "memory_op", "params": {"op": "put", "key": "k", "value": 1}, "estimated_cost_usd": 0.50}],
        )

    # 2. UNKNOWN / no-redispatch safety
    p_unk = await engine.analyze_and_plan(
        tenant_id="tenant_a",
        agent_id="agent_1",
        session_id="s_unk",
        user_message="Run ambig tool",
        explicit_steps=[{"step_id": "s_ambig", "step_type": "mcp_tool", "params": {"tool_name": "ambig_tool"}}],
    )
    unk_id = p_unk["plan"]["plan_id"]
    # Make mcp_bridge return unknown_reconciliation_required directly by wrapping execute_tool
    orig_exec = mcp_bridge.execute_tool

    async def _unk_exec(**kwargs: Any) -> Dict[str, Any]:
        return {"status": "unknown_reconciliation_required", "reconciliation_required": True, "message": "Gateway timeout"}

    mcp_bridge.execute_tool = _unk_exec  # type: ignore[method-assign]
    unk_res = await engine.execute_plan(tenant_id="tenant_a", plan_id=unk_id)
    assert unk_res.status == PlanStatus.UNKNOWN.value
    with pytest.raises(RuntimeError, match="reconciliation"):
        await engine.execute_plan(tenant_id="tenant_a", plan_id=unk_id)
    mcp_bridge.execute_tool = orig_exec  # type: ignore[method-assign]

    # 3. Cross-tenant isolation
    with pytest.raises(PermissionError):
        await engine.resume_or_get_plan("tenant_b", unk_id)

    # 4. n8n policy guard (blocked when disabled, allowed when policy permits)
    p_n8n = await engine.analyze_and_plan(
        tenant_id="tenant_a",
        agent_id="agent_1",
        session_id="s_n8n",
        user_message="Trigger n8n workflow",
        explicit_steps=[{"step_id": "s_n8n", "step_type": "n8n_workflow", "params": {"workflow_id": "wf_allowed", "risk_level": "medium"}}],
        auto_approve=True,
    )
    n8n_id = p_n8n["plan"]["plan_id"]
    failed_n8n = await engine.execute_plan(tenant_id="tenant_a", plan_id=n8n_id)
    assert failed_n8n.status == PlanStatus.FAILED.value
    assert "disabled by agent policy" in (failed_n8n.error or "") or "not in agent allowed_workflows" in (failed_n8n.error or "")

    # Reset and run with explicit AuthorizedAgentConfig allowing wf_allowed
    p_n8n_ok = await engine.analyze_and_plan(
        tenant_id="tenant_a",
        agent_id="agent_1",
        session_id="s_n8n",
        user_message="Trigger n8n workflow",
        explicit_steps=[{"step_id": "s_n8n", "step_type": "n8n_workflow", "params": {"workflow_id": "wf_allowed", "risk_level": "medium"}}],
        auto_approve=True,
    )
    auth_cfg = AuthorizedAgentConfig(
        tenant_id="tenant_a",
        agent_id="agent_1",
        name="Agent 1",
        model_id="openrouter/gpt-4o-mini",
        credential_mode="CENTRAL",
        system_prompt="Helpful assistant.",
        n8n_workflows=("wf_allowed",),
        n8n_workflow_policies={
            "wf_allowed": N8NWorkflowPolicy(workflow_id="wf_allowed", enabled=True, risk_level="medium"),
        },
    )
    ok_n8n = await engine.execute_plan(tenant_id="tenant_a", plan_id=p_n8n_ok["plan"]["plan_id"], authorized_config=auth_cfg)
    assert ok_n8n.status == PlanStatus.COMPLETED.value
    assert len(n8n.triggered) == 1


def test_http_session_plan_lifecycle_and_platform_ui(tmp_path: Path) -> None:
    repo = DurableRepoFake()
    repo.put_agent("tenant_a", "agent_1")
    repo.sessions["tenant_a::sess_http"] = {"session_id": "sess_http", "tenant_id": "tenant_a", "agent_id": "agent_1"}

    secret = "test-secret-3h2-0123456789abcdef0123456789abcdef"
    authenticator = PrincipalAuthenticator(
        signing_key=secret,
        issuer="nexus-test",
        audience="nexus-api",
    )
    now = int(time.time())
    token_a = jwt.encode(
        {
            "sub": "user_a",
            "tenant_id": "tenant_a",
            "permissions": ["agent:read", "agent:write", "tool:approve", "tool:execute", "tool:read"],
            "iat": now,
            "exp": now + 300,
            "jti": str(uuid.uuid4()),
            "iss": "nexus-test",
            "aud": "nexus-api",
        },
        secret,
        algorithm="HS256",
    )
    token_b = jwt.encode(
        {
            "sub": "user_b",
            "tenant_id": "tenant_b",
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

    deps = ControlPlaneDependencies(model_repo=repo, authenticator=authenticator, strict_mode=False)
    app = create_control_plane_app(deps=deps)
    client = TestClient(app)

    headers_a = {"Authorization": f"Bearer {token_a}"}
    headers_b = {"Authorization": f"Bearer {token_b}"}

    # Verify /platform HTML includes the Task Plan & Execution Runner controls
    html_res = client.get("/platform")
    assert html_res.status_code == 200
    assert "btn-chat-create-plan" in html_res.text
    assert "btn-chat-execute-plan" in html_res.text

    # Create plan
    c_res = client.post(
        "/api/v1/text/sessions/sess_http/plan",
        headers=headers_a,
        json={
            "message": "Remember this and render a short video clip",
            "idempotency_key": "http-plan-1",
            "steps": [
                {"step_id": "s1", "step_type": "memory_op", "params": {"op": "put", "key": "k1", "value": {"ok": True}}},
                {
                    "step_id": "s2",
                    "step_type": "media_workflow",
                    "depends_on": ["s1"],
                    "params": {"title": "HTTP Clip", "scenes": [{"scene_id": "sc1", "title": "S1", "prompt": "Sun", "duration_seconds": 1.0}], "execute_render": False},
                },
            ],
        },
    )
    assert c_res.status_code == 200
    plan_id = c_res.json()["plan"]["plan_id"]

    # Cross-tenant access denied
    cross_res = client.get(f"/api/v1/text/sessions/sess_http/plans/{plan_id}", headers=headers_b)
    assert cross_res.status_code in (403, 404)

    # Approve & execute
    ap_res = client.post(
        f"/api/v1/text/sessions/sess_http/plans/{plan_id}/approve",
        headers=headers_a,
        json={"decision": "approve", "reason": "Verified in test"},
    )
    assert ap_res.status_code == 200
    assert ap_res.json()["plan"]["approved"] is True

    ex_res = client.post(
        f"/api/v1/text/sessions/sess_http/plans/{plan_id}/execute",
        headers=headers_a,
        json={},
    )
    assert ex_res.status_code == 200
    assert ex_res.json()["plan"]["status"] == "COMPLETED"
