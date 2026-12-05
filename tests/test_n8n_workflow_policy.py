"""
Authoritative n8n Workflow Risk & Approval Policy Tests.
Covers offline policy enforcement and PostgreSQL-backed durable approval/fencing/RLS.
"""

from __future__ import annotations

import json
import secrets
import uuid
import pytest

from conftest import mint_test_principal_token
from src.core.agent_config import (
    AgentConfigurationError,
    AuthorizedAgentConfig,
    N8NWorkflowPolicy,
    resolve_authorized_agent_config,
)
from src.core.auth import PrincipalAuthenticator
from src.core.model_manager import (
    AmbiguousToolExecutionError,
    ExecutionMode,
    ModelManager,
    ToolCall,
)
from src.core.model_persistence import (
    ApprovalReplayError,
    ModelPersistenceError,
    PostgresModelRepository,
)
from src.tools.n8n_bridge import N8NWorkflowBridge


def _make_n8n_bridge(calls_out: list, *, timeout_on_call: bool = False) -> N8NWorkflowBridge:
    def _transport(req, timeout):
        calls_out.append({"url": req.full_url, "body": req.data})
        if timeout_on_call:
            raise TimeoutError("Simulated n8n gateway timeout")
        return json.dumps({"status": "ok", "dispatched": True}).encode("utf-8")

    return N8NWorkflowBridge(
        webhook_url="https://n8n.example.com/webhook/workflows",
        mock_mode=False,
        signing_secret="s" * 32,
        strict_mode=True,
        http_transport=_transport,
    )


def _make_mm(persistence=None) -> ModelManager:
    return ModelManager(
        execution_mode=ExecutionMode.MOCK_ALLOWED,
        register_default_openrouter=False,
        persistence=persistence,
    )


@pytest.mark.asyncio
async def test_01_and_02_high_risk_requires_approval_and_cannot_be_downgraded():
    calls = []
    n8n = _make_n8n_bridge(calls)
    mm = _make_mm()
    cfg = AuthorizedAgentConfig(
        tenant_id="tenant-a",
        agent_id="agent-1",
        name="Agent 1",
        model_id="test/model",
        credential_mode="TENANT",
        system_prompt="Help",
        n8n_workflows=("wire_transfer",),
        n8n_webhook_url="https://n8n.example.com/webhook/workflows",
        n8n_workflow_policies={
            "wire_transfer": N8NWorkflowPolicy(
                workflow_id="wire_transfer",
                enabled=True,
                risk_level="high",
                requires_human_approval=False,  # __post_init__ must force True for high-risk
                approval_policy_id="pol-fin-high",
            )
        },
    )
    assert cfg.n8n_workflow_policies["wire_transfer"].requires_human_approval is True

    audit = []
    # Caller explicitly passes requires_human_approval=False — must NOT downgrade!
    res = await mm.execute_authorized_tool_call(
        agent_config=cfg,
        session_id="sess-1",
        tool_call=ToolCall(id=f"tc-{uuid.uuid4().hex[:8]}", name="n8n:wire_transfer", arguments={"amount": 5000}),
        n8n_bridge=n8n,
        audit_sink=audit,
        requires_human_approval=False,
        strict_mode=True,
    )
    assert res["status"] == "PENDING_APPROVAL"
    assert calls == []
    assert audit[0]["authorization_decision"] == "APPROVAL_REQUIRED"
    assert audit[0]["risk_level"] == "high"
    assert audit[0]["approval_policy_id"] == "pol-fin-high"


@pytest.mark.asyncio
async def test_03_low_risk_workflow_follows_policy_and_allows_stricter_caller():
    calls = []
    n8n = _make_n8n_bridge(calls)
    mm = _make_mm()
    cfg = AuthorizedAgentConfig(
        tenant_id="tenant-a",
        agent_id="agent-1",
        name="Agent 1",
        model_id="test/model",
        credential_mode="TENANT",
        system_prompt="Help",
        n8n_workflows=("sync_crm", "notify_ops"),
        n8n_webhook_url="https://n8n.example.com/webhook/workflows",
        n8n_workflow_policies={
            "sync_crm": N8NWorkflowPolicy(
                workflow_id="sync_crm",
                enabled=True,
                risk_level="low",
                requires_human_approval=False,
            ),
            "notify_ops": N8NWorkflowPolicy(
                workflow_id="notify_ops",
                enabled=True,
                risk_level="low",
                requires_human_approval=True,
            ),
        },
    )

    # Low-risk with requires_human_approval=False executes
    res_exec = await mm.execute_authorized_tool_call(
        agent_config=cfg,
        session_id="sess-3",
        tool_call=ToolCall(id=f"tc-{uuid.uuid4().hex[:8]}", name="n8n:sync_crm", arguments={"id": "1"}),
        n8n_bridge=n8n,
        strict_mode=True,
    )
    assert res_exec["status"] == "COMMITTED"
    assert len(calls) == 1

    # Low-risk with policy requires_human_approval=True gates even if caller passes False
    res_gated = await mm.execute_authorized_tool_call(
        agent_config=cfg,
        session_id="sess-3",
        tool_call=ToolCall(id=f"tc-{uuid.uuid4().hex[:8]}", name="n8n:notify_ops", arguments={"msg": "hi"}),
        n8n_bridge=n8n,
        requires_human_approval=False,
        strict_mode=True,
    )
    assert res_gated["status"] == "PENDING_APPROVAL"
    assert len(calls) == 1

    # Caller may request stricter approval on a low-risk non-approval workflow
    res_stricter = await mm.execute_authorized_tool_call(
        agent_config=cfg,
        session_id="sess-3",
        tool_call=ToolCall(id=f"tc-{uuid.uuid4().hex[:8]}", name="n8n:sync_crm", arguments={"id": "2"}),
        n8n_bridge=n8n,
        requires_human_approval=True,
        strict_mode=True,
    )
    assert res_stricter["status"] == "PENDING_APPROVAL"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_04_and_05_unknown_and_disabled_workflows_denied():
    calls = []
    n8n = _make_n8n_bridge(calls)
    mm = _make_mm()
    cfg = AuthorizedAgentConfig(
        tenant_id="tenant-a",
        agent_id="agent-1",
        name="Agent 1",
        model_id="test/model",
        credential_mode="TENANT",
        system_prompt="Help",
        n8n_workflows=("disabled_wf",),
        n8n_webhook_url="https://n8n.example.com/webhook/workflows",
        n8n_workflow_policies={
            "disabled_wf": N8NWorkflowPolicy(
                workflow_id="disabled_wf",
                enabled=False,
                risk_level="low",
                requires_human_approval=False,
            )
        },
    )

    res_unknown = await mm.execute_authorized_tool_call(
        agent_config=cfg,
        session_id="sess-4",
        tool_call=ToolCall(id="tc-unk", name="n8n:unknown_wf", arguments={}),
        n8n_bridge=n8n,
        strict_mode=True,
    )
    assert res_unknown["status"] == "DENIED"
    assert res_unknown["error_code"] == "WORKFLOW_NOT_AUTHORIZED"

    res_disabled = await mm.execute_authorized_tool_call(
        agent_config=cfg,
        session_id="sess-4",
        tool_call=ToolCall(id="tc-dis", name="n8n:disabled_wf", arguments={}),
        n8n_bridge=n8n,
        strict_mode=True,
    )
    assert res_disabled["status"] == "DENIED"
    assert res_disabled["error_code"] == "WORKFLOW_DISABLED"
    assert calls == []


@pytest.mark.asyncio
async def test_06_empty_policy_fails_closed_in_strict_mode():
    calls = []
    n8n = _make_n8n_bridge(calls)
    mm = _make_mm()
    cfg = AuthorizedAgentConfig(
        tenant_id="tenant-a",
        agent_id="agent-1",
        name="Agent 1",
        model_id="test/model",
        credential_mode="TENANT",
        system_prompt="Help",
        n8n_workflows=("create_crm_lead",),
        n8n_webhook_url="https://n8n.example.com/webhook/workflows",
        n8n_workflow_policies={},
    )
    res = await mm.execute_authorized_tool_call(
        agent_config=cfg,
        session_id="sess-6",
        tool_call=ToolCall(id="tc-empty", name="n8n:create_crm_lead", arguments={}),
        n8n_bridge=n8n,
        strict_mode=True,
    )
    assert res["status"] == "DENIED"
    assert res["error_code"] == "N8N_POLICY_MISSING"
    assert calls == []


@pytest.mark.asyncio
async def test_07_cross_tenant_workflow_execution_and_resolution_denied():
    calls = []
    n8n = _make_n8n_bridge(calls)
    mm = _make_mm()
    cfg = AuthorizedAgentConfig(
        tenant_id="tenant-a",
        agent_id="agent-1",
        name="Agent 1",
        model_id="test/model",
        credential_mode="TENANT",
        system_prompt="Help",
        n8n_workflows=("tenant_b_wf",),
        n8n_webhook_url="https://n8n.example.com/webhook/workflows",
        n8n_workflow_policies={
            "tenant_b_wf": N8NWorkflowPolicy(
                workflow_id="tenant_b_wf",
                enabled=True,
                risk_level="low",
                requires_human_approval=False,
                tenant_id="tenant-b",
            )
        },
    )
    res = await mm.execute_authorized_tool_call(
        agent_config=cfg,
        session_id="sess-7",
        tool_call=ToolCall(id="tc-xt", name="n8n:tenant_b_wf", arguments={}),
        n8n_bridge=n8n,
        strict_mode=True,
    )
    assert res["status"] == "DENIED"
    assert res["error_code"] == "WORKFLOW_TENANT_MISMATCH"
    assert calls == []

    class _FakeRepo:
        def get_agent(self, tenant_id, agent_id):
            return {
                "tenant_id": tenant_id,
                "agent_id": agent_id,
                "model_id": "test/model",
                "credential_mode": "TENANT",
                "n8n_workflow_policies": {
                    "tenant_b_wf": {"enabled": True, "risk_level": "low", "tenant_id": "tenant-b"}
                },
            }

    with pytest.raises(AgentConfigurationError, match="mismatches agent tenant"):
        resolve_authorized_agent_config(
            tenant_id="tenant-a",
            agent_id="agent-1",
            model_repo=_FakeRepo(),
            strict_mode=True,
        )


@pytest.mark.asyncio
async def test_08_model_arguments_cannot_override_policy_or_identity():
    calls = []
    n8n = _make_n8n_bridge(calls)
    mm = _make_mm()
    cfg = AuthorizedAgentConfig(
        tenant_id="tenant-a",
        agent_id="agent-1",
        name="Agent 1",
        model_id="test/model",
        credential_mode="TENANT",
        system_prompt="Help",
        n8n_workflows=("sync_crm",),
        n8n_webhook_url="https://n8n.example.com/webhook/workflows",
        n8n_workflow_policies={
            "sync_crm": N8NWorkflowPolicy(workflow_id="sync_crm", enabled=True, risk_level="high")
        },
    )
    for bad_key, bad_val in [
        ("workflow_id", "other_wf"),
        ("risk_level", "low"),
        ("requires_human_approval", False),
        ("tenant_id", "tenant-b"),
        ("agent_id", "agent-admin"),
        ("approval_policy_id", "bypass"),
    ]:
        res = await mm.execute_authorized_tool_call(
            agent_config=cfg,
            session_id="sess-8",
            tool_call=ToolCall(id=f"tc-{bad_key}", name="n8n:sync_crm", arguments={bad_key: bad_val}),
            n8n_bridge=n8n,
            strict_mode=True,
        )
        assert res["status"] == "DENIED"
        assert res["error_code"] == "FORBIDDEN_ARGUMENT_OVERRIDE"
    assert calls == []


@pytest.mark.integration
@pytest.mark.asyncio
async def test_09_10_11_12_postgres_durable_approval_binding_timeout_and_idempotency(runtime_url):
    auth = PrincipalAuthenticator()
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=auth)
    tenant = f"tenant-n8n-{uuid.uuid4().hex[:8]}"
    req_token = mint_test_principal_token("agent-runner-1", tenant, ["tool:request"])
    app_token = mint_test_principal_token("human-approver-1", tenant, ["tool:approve"])

    calls = []
    n8n = _make_n8n_bridge(calls)
    mm = _make_mm(persistence=repo)
    cfg = AuthorizedAgentConfig(
        tenant_id=tenant,
        agent_id="agent-1",
        name="Agent 1",
        model_id="test/model",
        credential_mode="TENANT",
        system_prompt="Help",
        n8n_workflows=("refund_payment", "sync_crm"),
        n8n_webhook_url="https://n8n.example.com/webhook/workflows",
        n8n_workflow_policies={
            "refund_payment": N8NWorkflowPolicy(
                workflow_id="refund_payment",
                enabled=True,
                risk_level="destructive_financial",
                approval_policy_id="pol-refund",
            ),
            "sync_crm": N8NWorkflowPolicy(
                workflow_id="sync_crm",
                enabled=True,
                risk_level="low",
                requires_human_approval=False,
            ),
        },
    )

    # 10. Missing/invalid request_token fails closed before n8n network dispatch
    tc_id = f"tc-refund-{uuid.uuid4().hex[:8]}"
    with pytest.raises(Exception):
        await mm.execute_authorized_tool_call(
            agent_config=cfg,
            session_id="sess-db",
            tool_call=ToolCall(id=tc_id, name="n8n:refund_payment", arguments={"amount": 100}),
            n8n_bridge=n8n,
            request_token=None,
            strict_mode=True,
        )
    assert calls == []

    # 9. Register PENDING_APPROVAL with valid request_token; wrong workflow binding fails
    reg_res = await mm.execute_authorized_tool_call(
        agent_config=cfg,
        session_id="sess-db",
        tool_call=ToolCall(id=tc_id, name="n8n:refund_payment", arguments={"amount": 100}),
        n8n_bridge=n8n,
        request_token=req_token,
        requires_human_approval=False,  # cannot downgrade
        strict_mode=True,
    )
    assert reg_res["status"] == "PENDING_APPROVAL"
    assert calls == []

    with pytest.raises(ModelPersistenceError):
        repo.approve_tool_execution(
            tenant_id=tenant,
            tool_execution_id=tc_id,
            approval_token=app_token,
            expected_tool_name="wrong_workflow",
            expected_arguments={"amount": 100},
        )

    approved = repo.approve_tool_execution(
        tenant_id=tenant,
        tool_execution_id=tc_id,
        approval_token=app_token,
        expected_tool_name="refund_payment",
        expected_arguments={"amount": 100},
    )
    assert approved["status"] == "PENDING"

    # 12. Approval replay is rejected
    with pytest.raises(ApprovalReplayError):
        repo.approve_tool_execution(
            tenant_id=tenant,
            tool_execution_id=tc_id,
            approval_token=app_token,
            expected_tool_name="refund_payment",
            expected_arguments={"amount": 100},
        )

    # 12b. Idempotent low-risk execution commits once; retry returns deduplicated=True without duplicate dispatch
    tc_sync = f"tc-sync-{uuid.uuid4().hex[:8]}"
    first = await mm.execute_authorized_tool_call(
        agent_config=cfg,
        session_id="sess-db",
        tool_call=ToolCall(id=tc_sync, name="n8n:sync_crm", arguments={"lead": "acme"}),
        n8n_bridge=n8n,
        strict_mode=True,
    )
    assert first["status"] == "COMMITTED"
    assert len(calls) == 1

    second = await mm.execute_authorized_tool_call(
        agent_config=cfg,
        session_id="sess-db",
        tool_call=ToolCall(id=tc_sync, name="n8n:sync_crm", arguments={"lead": "acme"}),
        n8n_bridge=n8n,
        strict_mode=True,
    )
    assert second["status"] == "COMMITTED"
    assert second["deduplicated"] is True
    assert len(calls) == 1

    # 11. Ambiguous timeout persists UNKNOWN (never COMMITTED)
    timeout_calls = []
    n8n_timeout = _make_n8n_bridge(timeout_calls, timeout_on_call=True)
    tc_to = f"tc-to-{uuid.uuid4().hex[:8]}"
    with pytest.raises(AmbiguousToolExecutionError):
        await mm.execute_authorized_tool_call(
            agent_config=cfg,
            session_id="sess-db",
            tool_call=ToolCall(id=tc_to, name="n8n:sync_crm", arguments={"lead": "timeout"}),
            n8n_bridge=n8n_timeout,
            strict_mode=True,
        )
    rec = repo.get_tool_execution(tenant, tc_to)
    assert rec is not None
    assert rec[0] == "UNKNOWN"
