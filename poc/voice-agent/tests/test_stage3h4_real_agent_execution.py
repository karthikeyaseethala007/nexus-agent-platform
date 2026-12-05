"""Stage 3H.4 — Real Agent Execution Integration Tests.

Exercises the real Nexus runtime components:
- resolve_authorized_agent_config (tenant-scoped agent registry & authorization)
- ModelManager.execute_chat_with_fallback (model selection, credential mode, fallback, usage/cost)
- MultiAgentOrchestrator (real specialist delegation & budget enforcement)
- TenantScopedMCPRegistry + MCPToolBridge
- IsolatedMediaCoordinator (local media project & render submission)
- AgentMemoryStore + ConversationalExecutionEngine + FastAPI control-plane endpoints

Only the external LLM provider HTTP boundary (ProviderType.OPENROUTER adapter) is mocked.
"""

from __future__ import annotations

import asyncio
import json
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

from src.core.agent_workspace import AgentMemoryStore
from src.core.auth import PrincipalAuthenticator
from src.core.conversational_execution import (
    ConversationalExecutionEngine,
    PlanStatus,
    StepStatus,
    StepType,
)
from src.core.media_workspace import IsolatedMediaCoordinator
from src.core.model_manager import (
    BaseProviderAdapter,
    ChatRequest,
    ChatResponse,
    ModelLifecycle,
    ModelManager,
    ModelMetadata,
    ModelPricing,
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderType,
    TokenUsage,
)
from src.tools.mcp_bridge import MCPToolBridge, TenantScopedMCPRegistry
from src.web.server import ControlPlaneDependencies, create_control_plane_app


class _RealRuntimeRepo:
    """In-memory repository implementing Nexus agent, model, delegation, and tool execution contracts."""

    def __init__(self) -> None:
        self.agents: Dict[str, Dict[str, Any]] = {}
        self.tool_executions: Dict[str, Dict[str, Any]] = {}
        self.delegations: Dict[str, Dict[str, Any]] = {}
        self.sessions: Dict[str, Dict[str, Any]] = {}
        self.usage_events: List[Dict[str, Any]] = []
        self.model_configs: Dict[str, List[Dict[str, Any]]] = {}

    def health_check(self) -> bool:
        return True

    def put_agent(
        self,
        tenant_id: str,
        agent_id: str,
        *,
        model_id: str = "openrouter/gpt-4o-mini",
        fallback_models: Optional[List[str]] = None,
        enabled: bool = True,
        revoked: bool = False,
        allowed_tools: Optional[List[str]] = None,
        system_prompt: str = "You are a helpful Nexus agent.",
    ) -> None:
        self.agents[f"{tenant_id}::{agent_id}"] = {
            "tenant_id": tenant_id,
            "agent_id": agent_id,
            "name": agent_id,
            "model_id": model_id,
            "fallback_models": list(fallback_models or []),
            "credential_mode": "CENTRAL",
            "system_prompt": system_prompt,
            "enabled": enabled,
            "revoked": revoked,
            "allowed_tools": list(allowed_tools or []),
            "status": "active" if enabled and not revoked else "disabled",
            "voice_config": {},
        }
        cfgs = self.model_configs.setdefault(tenant_id, [])
        for mid in [model_id, *(fallback_models or [])]:
            if not any(c["model_id"] == mid for c in cfgs):
                cfgs.append({"model_id": mid, "enabled": True, "credential_mode": "CENTRAL"})

    def get_agent(self, tenant_id: str, agent_id: str) -> Optional[Dict[str, Any]]:
        rec = self.agents.get(f"{tenant_id}::{agent_id}")
        return dict(rec) if rec else None

    def list_agents(self, tenant_id: str) -> List[Dict[str, Any]]:
        return [dict(v) for k, v in self.agents.items() if k.startswith(f"{tenant_id}::")]

    def list_model_configs(self, tenant_id: str) -> List[Dict[str, Any]]:
        return list(self.model_configs.get(tenant_id, []))

    def record_usage_event(self, **kwargs: Any) -> None:
        self.usage_events.append(dict(kwargs))

    def record_usage(self, *args: Any, **kwargs: Any) -> None:
        self.usage_events.append({"args": args, **kwargs})

    def upsert_agent_memory(self, tenant_id: str, agent_id: str, namespace: str, key: str, value: Any, **kwargs: Any) -> Dict[str, Any]:
        rec = self.agents[f"{tenant_id}::{agent_id}"]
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

    def list_agent_memory(self, tenant_id: str, agent_id: str, namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        rec = self.agents.get(f"{tenant_id}::{agent_id}")
        if not rec:
            return []
        mem = rec.get("voice_config", {}).get("agent_memory", {})
        out: List[Dict[str, Any]] = []
        for ns_name, items in mem.items():
            if namespace is not None and ns_name != namespace:
                continue
            out.extend(dict(v) for v in items.values())
        return out

    def delete_agent_memory(self, tenant_id: str, agent_id: str, namespace: str, key: str) -> bool:
        rec = self.agents.get(f"{tenant_id}::{agent_id}")
        if not rec:
            return False
        ns = rec.get("voice_config", {}).get("agent_memory", {}).get(namespace, {})
        return ns.pop(key, None) is not None

    def register_tool_execution(
        self,
        tenant_id: str,
        tool_execution_id: str,
        tool_name: str,
        arguments: Dict[str, Any],
        requires_human_approval: bool = False,
        agent_id: Optional[str] = None,
        **kwargs: Any,
    ) -> bool:
        key = f"{tenant_id}::{tool_execution_id}"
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
            return True
        return False

    def start_tool_execution_fenced(self, tenant_id: str, tool_execution_id: str) -> str:
        rec = self.tool_executions[f"{tenant_id}::{tool_execution_id}"]
        nonce = f"nonce_{uuid.uuid4().hex[:10]}"
        rec["fencing_nonce"] = nonce
        rec["status"] = "EXECUTING"
        return nonce

    def commit_tool_execution(
        self,
        tenant_id: str,
        tool_execution_id: str,
        result_payload: Dict[str, Any],
        expected_nonce: Optional[str] = None,
    ) -> None:
        rec = self.tool_executions[f"{tenant_id}::{tool_execution_id}"]
        if expected_nonce is not None and rec.get("fencing_nonce") != expected_nonce:
            raise RuntimeError("Stale fencing nonce")
        rec["status"] = "COMMITTED"
        rec["result_payload"] = dict(result_payload)

    def fail_tool_execution(
        self,
        tenant_id: str,
        tool_execution_id: str,
        error_details: str,
        is_ambiguous: bool = False,
        expected_nonce: Optional[str] = None,
    ) -> None:
        rec = self.tool_executions[f"{tenant_id}::{tool_execution_id}"]
        if expected_nonce is not None and rec.get("fencing_nonce") != expected_nonce:
            raise RuntimeError("Stale fencing nonce")
        rec["status"] = "UNKNOWN" if is_ambiguous else "FAILED"
        rec["error_details"] = error_details

    def get_tool_execution_record(self, tenant_id: str, tool_execution_id: str) -> Optional[Dict[str, Any]]:
        rec = self.tool_executions.get(f"{tenant_id}::{tool_execution_id}")
        return dict(rec) if rec else None

    def get_agent_session_ownership(self, session_id: str, tenant_id: str) -> Optional[Dict[str, Any]]:
        rec = self.sessions.get(f"{tenant_id}::{session_id}")
        return dict(rec) if rec else None

    # MultiAgentOrchestrator persistence hooks
    def create_delegation(self, tenant_id: str, record: Dict[str, Any]) -> Dict[str, Any]:
        key = f"{tenant_id}::{record['delegation_id']}"
        self.delegations[key] = dict(record)
        return dict(record)

    def get_delegation(self, tenant_id: str, delegation_id: str) -> Optional[Dict[str, Any]]:
        rec = self.delegations.get(f"{tenant_id}::{delegation_id}")
        return dict(rec) if rec else None

    def get_delegation_by_idempotency(self, tenant_id: str, idempotency_key: str) -> Optional[Dict[str, Any]]:
        for k, rec in self.delegations.items():
            if k.startswith(f"{tenant_id}::") and rec.get("idempotency_key") == idempotency_key:
                return dict(rec)
        return None

    def update_delegation(self, tenant_id: str, delegation_id: str, updates: Dict[str, Any]) -> Dict[str, Any]:
        rec = self.delegations[f"{tenant_id}::{delegation_id}"]
        rec.update(updates)
        return dict(rec)


class _StubExternalLLMAdapter(BaseProviderAdapter):
    """Mocks ONLY the external OpenRouter HTTP transport; ModelManager runs all routing/fallback/accounting."""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.fail_models: set[str] = set()
        self.timeout_models: set[str] = set()

    async def execute_chat(self, request: ChatRequest, model_meta: ModelMetadata, credential: str) -> ChatResponse:
        self.calls.append({"model_id": model_meta.model_id, "agent_id": request.agent_id, "tenant_id": request.tenant_id})
        if model_meta.model_id in self.timeout_models:
            raise ProviderTimeoutError(f"Simulated upstream timeout for {model_meta.model_id}")
        if model_meta.model_id in self.fail_models:
            raise ProviderResponseError(f"Simulated upstream 502 for {model_meta.model_id}")
        last_user = next((m["content"] for m in reversed(request.messages) if m["role"] == "user"), "")
        return ChatResponse(
            content=f"[{model_meta.model_id}] {last_user[:80]}",
            model_id=model_meta.model_id,
            provider=model_meta.provider.value,
            usage=TokenUsage(prompt_tokens=20, completion_tokens=15, total_tokens=35),
            cost_usd=0.0025,
            request_id=request.request_id,
            credential_mode="CENTRAL",
        )


def _build_real_model_manager(repo: _RealRuntimeRepo, adapter: _StubExternalLLMAdapter) -> ModelManager:
    mm = ModelManager(
        persistence=repo,
        central_openrouter_key_resolver=lambda: "sk-or-test-ephemeral-secret-do-not-leak",
        register_default_openrouter=False,
    )
    for mid in ("openrouter/gpt-4o-mini", "openrouter/claude-3.5-sonnet"):
        mm.catalog[mid] = ModelMetadata(
            model_id=mid,
            provider=ProviderType.OPENROUTER,
            display_name=mid,
            lifecycle=list(ModelLifecycle)[0],
            context_window=128000,
            max_output_tokens=16384,
            pricing=ModelPricing(input_usd_per_m=0.15, cached_input_usd_per_m=0.075, output_usd_per_m=0.60),
        )
    mm.adapters[ProviderType.OPENROUTER] = adapter
    return mm


@pytest.mark.asyncio
async def test_real_agent_runtime_model_manager_delegation_mcp_and_media() -> None:
    repo = _RealRuntimeRepo()
    repo.put_agent("tenant_a", "agent_lead", model_id="openrouter/gpt-4o-mini", fallback_models=["openrouter/claude-3.5-sonnet"])
    repo.put_agent("tenant_a", "agent_specialist", model_id="openrouter/claude-3.5-sonnet")

    adapter = _StubExternalLLMAdapter()
    mm = _build_real_model_manager(repo, adapter)

    registry = TenantScopedMCPRegistry()
    registry.register_server_tools(
        tenant_id="tenant_a",
        server_id="srv_real",
        tools={"echo_real": {"description": "echo", "risk_level": "read_only", "handler": lambda text="": {"echoed": text}}},
    )
    mcp_bridge = MCPToolBridge(registry=registry, enabled_tools={"echo_real"})

    engine = ConversationalExecutionEngine(
        model_repo=repo,
        model_manager=mm,
        mcp_bridge=mcp_bridge,
        media_coordinator=IsolatedMediaCoordinator(model_repo=repo),
        memory_store=AgentMemoryStore(model_repo=repo),
    )

    created = await engine.analyze_and_plan(
        tenant_id="tenant_a",
        agent_id="agent_lead",
        session_id="sess_real_1",
        user_message="Analyze, delegate, echo, and prepare media",
        explicit_steps=[
            {"step_id": "s_agent", "step_type": StepType.AGENT_TURN.value, "params": {"prompt": "Draft launch angle"}},
            {"step_id": "s_del", "step_type": StepType.DELEGATE_AGENT.value, "depends_on": ["s_agent"], "params": {"specialist_agent_id": "agent_specialist", "task_prompt": "$step.s_agent.content"}},
            {"step_id": "s_mcp", "step_type": StepType.MCP_TOOL.value, "depends_on": ["s_del"], "params": {"tool_name": "echo_real", "arguments": {"text": "$step.s_del.output.summary"}}},
            {"step_id": "s_media", "step_type": StepType.MEDIA_WORKFLOW.value, "depends_on": ["s_mcp"], "params": {"title": "Real Runtime Clip", "scenes": [{"prompt": "Sky", "duration_seconds": 1.0}], "execute_render": False}},
        ],
    )
    pid = created["plan"]["plan_id"]
    await engine.approve_plan(tenant_id="tenant_a", plan_id=pid, approved_by="approver_1")
    completed = await engine.execute_plan(tenant_id="tenant_a", plan_id=pid)

    assert completed.status == PlanStatus.COMPLETED.value
    assert all(s.status == StepStatus.COMPLETED.value for s in completed.steps)
    # Per-agent model selection verified (lead used gpt-4o-mini, specialist used claude-3.5-sonnet)
    assert completed.steps[0].result["model_id"] == "openrouter/gpt-4o-mini"
    assert completed.steps[1].result["output"]["model_id"] == "openrouter/claude-3.5-sonnet"
    assert completed.total_tokens >= 70
    assert completed.actual_cost_usd > 0
    # Credentials must never leak into serialized plan
    serialized = json.dumps(completed.to_dict())
    assert "sk-or-test-ephemeral-secret-do-not-leak" not in serialized


@pytest.mark.asyncio
async def test_disabled_agent_fallback_timeout_unknown_retry_and_n8n_policy() -> None:
    repo = _RealRuntimeRepo()
    repo.put_agent("tenant_a", "agent_disabled", enabled=False)
    repo.put_agent("tenant_a", "agent_fb", model_id="openrouter/gpt-4o-mini", fallback_models=["openrouter/claude-3.5-sonnet"])

    adapter = _StubExternalLLMAdapter()
    mm = _build_real_model_manager(repo, adapter)
    engine = ConversationalExecutionEngine(
        model_repo=repo,
        model_manager=mm,
        memory_store=AgentMemoryStore(model_repo=repo),
    )

    # 1. Disabled agent rejected
    p_dis = await engine.analyze_and_plan(
        tenant_id="tenant_a",
        agent_id="agent_disabled",
        session_id="s_dis",
        user_message="Run turn",
        explicit_steps=[{"step_id": "s1", "step_type": StepType.AGENT_TURN.value, "params": {"prompt": "Hi"}}],
    )
    with pytest.raises(PermissionError):
        await engine.execute_plan(tenant_id="tenant_a", plan_id=p_dis["plan"]["plan_id"])

    # 2. Fallback model selection when primary fails
    adapter.fail_models.add("openrouter/gpt-4o-mini")
    p_fb = await engine.analyze_and_plan(
        tenant_id="tenant_a",
        agent_id="agent_fb",
        session_id="s_fb",
        user_message="Fallback turn",
        explicit_steps=[{"step_id": "s1", "step_type": StepType.AGENT_TURN.value, "params": {"prompt": "Hello fallback"}}],
    )
    res_fb = await engine.execute_plan(tenant_id="tenant_a", plan_id=p_fb["plan"]["plan_id"])
    assert res_fb.status == PlanStatus.COMPLETED.value
    assert res_fb.steps[0].result["model_id"] == "openrouter/claude-3.5-sonnet"
    adapter.fail_models.clear()

    # 3. Provider timeout across all candidates -> UNKNOWN and no duplicate redispatch
    adapter.timeout_models.update({"openrouter/gpt-4o-mini", "openrouter/claude-3.5-sonnet"})
    p_to = await engine.analyze_and_plan(
        tenant_id="tenant_a",
        agent_id="agent_fb",
        session_id="s_to",
        user_message="Timeout turn",
        explicit_steps=[{"step_id": "s1", "step_type": StepType.AGENT_TURN.value, "params": {"prompt": "Timeout test"}}],
    )
    res_to = await engine.execute_plan(tenant_id="tenant_a", plan_id=p_to["plan"]["plan_id"])
    assert res_to.status == PlanStatus.UNKNOWN.value
    calls_before = len(adapter.calls)
    with pytest.raises(RuntimeError, match="reconciliation"):
        await engine.execute_plan(tenant_id="tenant_a", plan_id=p_to["plan"]["plan_id"])
    assert len(adapter.calls) == calls_before
    adapter.timeout_models.clear()

    # 4. n8n blocked by legal-review / agent policy
    p_n8n = await engine.analyze_and_plan(
        tenant_id="tenant_a",
        agent_id="agent_fb",
        session_id="s_n8n",
        user_message="Trigger n8n",
        explicit_steps=[{"step_id": "s1", "step_type": StepType.N8N_WORKFLOW.value, "params": {"workflow_id": "wf_x"}}],
        auto_approve=True,
    )
    res_n8n = await engine.execute_plan(tenant_id="tenant_a", plan_id=p_n8n["plan"]["plan_id"])
    assert res_n8n.status == PlanStatus.FAILED.value
    assert "not in agent allowed_workflows" in (res_n8n.error or "")


def test_http_real_agent_plan_and_platform_ui() -> None:
    repo = _RealRuntimeRepo()
    repo.put_agent("tenant_a", "agent_lead", model_id="openrouter/gpt-4o-mini")
    repo.sessions["tenant_a::sess_http_real"] = {"session_id": "sess_http_real", "tenant_id": "tenant_a", "agent_id": "agent_lead"}

    adapter = _StubExternalLLMAdapter()
    mm = _build_real_model_manager(repo, adapter)

    secret = "stage3h4-signing-key-material-32-bytes-minimum!!"
    auth = PrincipalAuthenticator(signing_key=secret, issuer="nexus-test", audience="nexus-api")
    now = int(time.time())
    tok_a = jwt.encode(
        {"sub": "u_a", "tenant_id": "tenant_a", "permissions": ["agent:read", "agent:write", "tool:approve", "tool:execute"], "iat": now, "exp": now + 300, "jti": str(uuid.uuid4()), "iss": "nexus-test", "aud": "nexus-api"},
        secret,
        algorithm="HS256",
    )
    tok_b = jwt.encode(
        {"sub": "u_b", "tenant_id": "tenant_b", "permissions": ["agent:read", "agent:write"], "iat": now, "exp": now + 300, "jti": str(uuid.uuid4()), "iss": "nexus-test", "aud": "nexus-api"},
        secret,
        algorithm="HS256",
    )

    deps = ControlPlaneDependencies(model_repo=repo, model_manager=mm, authenticator=auth, strict_mode=False)
    app = create_control_plane_app(deps=deps)
    client = TestClient(app)

    html = client.get("/platform")
    assert html.status_code == 200
    assert "plan-status-summary" in html.text

    c_res = client.post(
        "/api/v1/text/sessions/sess_http_real/plan",
        headers={"Authorization": f"Bearer {tok_a}"},
        json={
            "message": "Run real agent turn",
            "steps": [{"step_id": "s1", "step_type": "agent_turn", "params": {"prompt": "Summarize Nexus"}}],
        },
    )
    assert c_res.status_code == 200
    pid = c_res.json()["plan"]["plan_id"]

    # Cross-tenant rejected
    assert client.get(f"/api/v1/text/sessions/sess_http_real/plans/{pid}", headers={"Authorization": f"Bearer {tok_b}"}).status_code in (403, 404)

    ex_res = client.post(
        f"/api/v1/text/sessions/sess_http_real/plans/{pid}/execute",
        headers={"Authorization": f"Bearer {tok_a}"},
        json={},
    )
    assert ex_res.status_code == 200
    body = ex_res.json()["plan"]
    assert body["status"] == "COMPLETED"
    assert body["steps"][0]["result"]["model_id"] == "openrouter/gpt-4o-mini"
    assert body["total_tokens"] == 35
