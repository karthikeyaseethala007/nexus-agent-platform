"""Stage 3H.3 — Real PostgreSQL-Backed Conversational Execution & Recovery Tests.

Connects ONLY to an isolated scratch PostgreSQL 16 instance on 127.0.0.1:5433
(database `nexus_integration_test`) via `NEXUS_DB_TEST_URL` (nexus_app) and
`NEXUS_DB_TEST_MAINT_URL` (nexus_maintenance).
Never falls back to operational Nexus databases, never provisions infrastructure,
and fails closed if test database configuration is missing.
"""

from __future__ import annotations

import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import jwt
import pytest
from fastapi.testclient import TestClient

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None  # type: ignore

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
from src.core.model_persistence import (
    ApprovalReplayError,
    ConcurrentToolExecutionError,
    InvalidStateTransitionError,
    PostgresModelRepository,
    UnauthorizedApproverError,
)
from src.tools.mcp_bridge import MCPToolBridge, TenantScopedMCPRegistry
from src.web.server import ControlPlaneDependencies, create_control_plane_app

_TEST_SECRET = "stage3h3-pg-signing-key-material-32-bytes-min!!"
_EPHEMERAL_TEST_KEK = os.urandom(32)


def _assert_isolated_scratch_url(url: str, label: str) -> str:
    from src.core.db_config import assert_isolated_test_db_url
    return assert_isolated_test_db_url(url, label=label)


def _get_test_urls() -> Tuple[str, str]:
    app_url = os.environ.get("NEXUS_DB_TEST_URL", "").strip()
    maint_url = os.environ.get("NEXUS_DB_TEST_MAINT_URL", "").strip()
    if not app_url or not maint_url:
        pytest.skip("NEXUS_DB_TEST_URL / NEXUS_DB_TEST_MAINT_URL not configured for scratch PostgreSQL.")
    return (
        _assert_isolated_scratch_url(app_url, "NEXUS_DB_TEST_URL"),
        _assert_isolated_scratch_url(maint_url, "NEXUS_DB_TEST_MAINT_URL"),
    )


def _make_auth() -> PrincipalAuthenticator:
    return PrincipalAuthenticator(
        signing_key=_TEST_SECRET,
        issuer="nexus-test",
        audience="nexus-api",
    )


def _mint_token(
    *,
    sub: str,
    tenant_id: str,
    permissions: List[str],
) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": sub,
            "tenant_id": tenant_id,
            "permissions": permissions,
            "iat": now,
            "exp": now + 600,
            "jti": str(uuid.uuid4()),
            "iss": "nexus-test",
            "aud": "nexus-api",
        },
        _TEST_SECRET,
        algorithm="HS256",
    )


def _new_repo(app_url: str, auth: PrincipalAuthenticator) -> PostgresModelRepository:
    from src.core.db_config import assert_scratch_db_marker_on_connection
    with psycopg.connect(app_url, autocommit=True) as conn:
        assert_scratch_db_marker_on_connection(conn)
    repo = PostgresModelRepository(app_url, master_kek=_EPHEMERAL_TEST_KEK, authenticator=auth)
    return repo


def _close_repo(repo: PostgresModelRepository) -> None:
    pool = getattr(repo, "_pool", None)
    if pool is not None and hasattr(pool, "close"):
        pool.close()


def _cleanup_tenant(repo: PostgresModelRepository, tenant_id: str) -> None:
    with repo.tenant_context(tenant_id) as cur:
        cur.execute("DELETE FROM model_tool_executions WHERE tenant_id = %s;", (tenant_id,))
        cur.execute("DELETE FROM control_agents WHERE tenant_id = %s;", (tenant_id,))


def _seed_agent(repo: PostgresModelRepository, tenant_id: str, agent_id: str) -> None:
    repo.create_agent(
        tenant_id,
        {
            "agent_id": agent_id,
            "name": f"Agent {agent_id}",
            "model_id": "openrouter/gpt-4o-mini",
            "credential_mode": "CENTRAL",
            "system_prompt": "Helpful assistant.",
            "enabled": True,
        },
    )


@pytest.fixture(scope="module")
def pg_env() -> Tuple[str, str, PrincipalAuthenticator]:
    if psycopg is None:
        pytest.skip("psycopg is not installed.")
    app_url, maint_url = _get_test_urls()
    auth = _make_auth()
    repo = _new_repo(app_url, auth)
    try:
        assert repo.health_check() is True
    finally:
        _close_repo(repo)
    return app_url, maint_url, auth


@pytest.mark.asyncio
async def test_01_plan_persistence_restart_reconnection_and_idempotency(
    pg_env: Tuple[str, str, PrincipalAuthenticator],
) -> None:
    app_url, _, auth = pg_env
    tenant_id = f"t_3h3_{uuid.uuid4().hex[:8]}"
    agent_id = "agent_main"
    session_id = "sess_pg_1"
    req_tok = _mint_token(
        sub="requester_1",
        tenant_id=tenant_id,
        permissions=["agent:read", "agent:write", "tool:execute", "tool:request"],
    )

    repo1 = _new_repo(app_url, auth)
    try:
        _seed_agent(repo1, tenant_id, agent_id)
        eng1 = ConversationalExecutionEngine(
            model_repo=repo1,
            memory_store=AgentMemoryStore(model_repo=repo1),
        )
        created = await eng1.analyze_and_plan(
            tenant_id=tenant_id,
            agent_id=agent_id,
            session_id=session_id,
            user_message="Remember brief and render video clip",
            idempotency_key="pg-idem-1",
            request_token=req_tok,
            explicit_steps=[
                {
                    "step_id": "s1",
                    "step_type": StepType.MEMORY_OP.value,
                    "title": "Store context",
                    "params": {"op": "put", "namespace": "notes", "key": "k1", "value": {"v": 1}},
                    "estimated_cost_usd": 0.01,
                },
                {
                    "step_id": "s2",
                    "step_type": StepType.MEDIA_WORKFLOW.value,
                    "title": "Render clip",
                    "depends_on": ["s1"],
                    "estimated_cost_usd": 0.09,
                    "params": {"title": "PG Clip", "scenes": [{"prompt": "Ocean", "duration_seconds": 1.0}]},
                },
            ],
        )
        plan_id = created["plan"]["plan_id"]
        assert created["plan"]["status"] == PlanStatus.AWAITING_APPROVAL.value
        assert created["plan"]["estimated_cost_usd"] == pytest.approx(0.10)
    finally:
        _close_repo(repo1)

    # Reconnect with a brand-new repository & engine instance
    repo2 = _new_repo(app_url, auth)
    try:
        eng2 = ConversationalExecutionEngine(
            model_repo=repo2,
            memory_store=AgentMemoryStore(model_repo=repo2),
        )
        reloaded = await eng2.resume_or_get_plan(tenant_id, plan_id)
        assert reloaded is not None
        assert reloaded.plan_id == plan_id
        assert reloaded.status == PlanStatus.AWAITING_APPROVAL.value
        assert [s.step_id for s in reloaded.steps] == ["s1", "s2"]
        assert reloaded.steps[1].depends_on == ["s1"]

        listed = await eng2.list_session_plans(tenant_id, session_id, agent_id=agent_id)
        assert any(p["plan_id"] == plan_id for p in listed)

        # Idempotency survives DB reconnection
        replay = await eng2.analyze_and_plan(
            tenant_id=tenant_id,
            agent_id=agent_id,
            session_id=session_id,
            user_message="Remember brief and render video clip",
            idempotency_key="pg-idem-1",
            request_token=req_tok,
        )
        assert replay["idempotent_replay"] is True
        assert replay["plan"]["plan_id"] == plan_id
    finally:
        _cleanup_tenant(repo2, tenant_id)
        _close_repo(repo2)


@pytest.mark.asyncio
async def test_02_approval_durability_separation_of_duties_and_rejection(
    pg_env: Tuple[str, str, PrincipalAuthenticator],
) -> None:
    app_url, _, auth = pg_env
    tenant_id = f"t_3h3_{uuid.uuid4().hex[:8]}"
    other_tenant = f"t_3h3_{uuid.uuid4().hex[:8]}"
    agent_id = "agent_appr"
    req_tok = _mint_token(sub="user_req", tenant_id=tenant_id, permissions=["agent:write", "tool:execute", "tool:request", "tool:approve"])
    appr_tok = _mint_token(sub="user_appr", tenant_id=tenant_id, permissions=["tool:approve"])
    bad_perm_tok = _mint_token(sub="user_other", tenant_id=tenant_id, permissions=["agent:read"])
    cross_tok = _mint_token(sub="user_cross", tenant_id=other_tenant, permissions=["tool:approve"])

    repo1 = _new_repo(app_url, auth)
    try:
        _seed_agent(repo1, tenant_id, agent_id)
        eng1 = ConversationalExecutionEngine(model_repo=repo1, memory_store=AgentMemoryStore(model_repo=repo1))

        p_app = await eng1.analyze_and_plan(
            tenant_id=tenant_id,
            agent_id=agent_id,
            session_id="s_appr",
            user_message="Render clip",
            request_token=req_tok,
            explicit_steps=[{"step_id": "s1", "step_type": StepType.MEMORY_OP.value, "requires_approval": True, "params": {"op": "put", "key": "k", "value": 1}}],
        )
        plan_app_id = p_app["plan"]["plan_id"]

        # Blocked before approval
        blocked = await eng1.execute_plan(tenant_id=tenant_id, plan_id=plan_app_id, request_token=req_tok)
        assert blocked.status == PlanStatus.AWAITING_APPROVAL.value

        # Self-approval / unauthorized / cross-tenant rejected
        with pytest.raises(UnauthorizedApproverError):
            await eng1.approve_plan(tenant_id=tenant_id, plan_id=plan_app_id, approved_by="user_req", approval_token=req_tok)
        with pytest.raises(Exception):
            await eng1.approve_plan(tenant_id=tenant_id, plan_id=plan_app_id, approved_by="user_other", approval_token=bad_perm_tok)
        with pytest.raises(Exception):
            await eng1.approve_plan(tenant_id=tenant_id, plan_id=plan_app_id, approved_by="user_cross", approval_token=cross_tok)

        # Valid approval
        await eng1.approve_plan(tenant_id=tenant_id, plan_id=plan_app_id, approved_by="user_appr", approval_token=appr_tok)

        # Duplicate approval replay rejected
        with pytest.raises(ApprovalReplayError):
            await eng1.approve_plan(tenant_id=tenant_id, plan_id=plan_app_id, approved_by="user_appr", approval_token=appr_tok)

        # Rejection plan
        p_rej = await eng1.analyze_and_plan(
            tenant_id=tenant_id,
            agent_id=agent_id,
            session_id="s_rej",
            user_message="Reject me",
            request_token=req_tok,
            explicit_steps=[{"step_id": "s1", "step_type": StepType.MEMORY_OP.value, "requires_approval": True, "params": {"op": "put", "key": "k2", "value": 2}}],
        )
        plan_rej_id = p_rej["plan"]["plan_id"]
        await eng1.approve_plan(
            tenant_id=tenant_id,
            plan_id=plan_rej_id,
            approved_by="user_appr",
            decision="reject",
            reason="Policy denied",
            approval_token=appr_tok,
        )
    finally:
        _close_repo(repo1)

    # Reconnect and verify both approval & rejection persisted
    repo2 = _new_repo(app_url, auth)
    try:
        eng2 = ConversationalExecutionEngine(model_repo=repo2, memory_store=AgentMemoryStore(model_repo=repo2))
        reloaded_app = await eng2.resume_or_get_plan(tenant_id, plan_app_id)
        assert reloaded_app is not None
        assert reloaded_app.approved is True
        assert reloaded_app.status == PlanStatus.APPROVED.value

        reloaded_rej = await eng2.resume_or_get_plan(tenant_id, plan_rej_id)
        assert reloaded_rej is not None
        assert reloaded_rej.status == PlanStatus.CANCELLED.value
        with pytest.raises(ValueError, match="cancelled"):
            await eng2.execute_plan(tenant_id=tenant_id, plan_id=plan_rej_id)
    finally:
        _cleanup_tenant(repo2, tenant_id)
        _close_repo(repo2)


@pytest.mark.asyncio
async def test_03_fencing_stale_nonce_rollback_and_unknown_guard(
    pg_env: Tuple[str, str, PrincipalAuthenticator],
) -> None:
    app_url, _, auth = pg_env
    tenant_id = f"t_3h3_{uuid.uuid4().hex[:8]}"
    agent_id = "agent_fence"
    repo = _new_repo(app_url, auth)
    try:
        _seed_agent(repo, tenant_id, agent_id)
        registry = TenantScopedMCPRegistry()
        registry.register_server_tools(
            tenant_id=tenant_id,
            server_id="srv_unk",
            tools={"t_unk": {"description": "unk", "risk_level": "read_only", "handler": lambda: {"ok": True}}},
        )
        mcp_bridge = MCPToolBridge(registry=registry, enabled_tools={"t_unk"})

        async def _ambig(**kwargs: Any) -> Dict[str, Any]:
            return {"status": "unknown_reconciliation_required", "reconciliation_required": True, "message": "PG timeout"}

        mcp_bridge.execute_tool = _ambig  # type: ignore[method-assign]
        eng = ConversationalExecutionEngine(
            model_repo=repo,
            mcp_bridge=mcp_bridge,
            memory_store=AgentMemoryStore(model_repo=repo),
        )
        p = await eng.analyze_and_plan(
            tenant_id=tenant_id,
            agent_id=agent_id,
            session_id="s_fence",
            user_message="Run ambiguous tool",
            explicit_steps=[{"step_id": "s1", "step_type": StepType.MCP_TOOL.value, "params": {"tool_name": "t_unk"}}],
        )
        plan_id = p["plan"]["plan_id"]
        exec_id = eng._exec_id(plan_id)

        # Direct fencing & stale nonce checks in PostgreSQL
        nonce1 = repo.start_tool_execution_fenced(tenant_id, exec_id)
        with pytest.raises(ConcurrentToolExecutionError):
            repo.start_tool_execution_fenced(tenant_id, exec_id)
        with pytest.raises(InvalidStateTransitionError):
            repo.commit_tool_execution(tenant_id, exec_id, {"fake": True}, expected_nonce="stale-nonce-000")

        # Rollback inside tenant_context leaves no partial update
        with pytest.raises(RuntimeError):
            with repo.tenant_context(tenant_id) as cur:
                cur.execute("UPDATE model_tool_executions SET error_details = 'should_rollback' WHERE tool_execution_id = %s;", (exec_id,))
                raise RuntimeError("Simulated crash")
        rec_after_rb = repo.get_tool_execution_record(tenant_id, exec_id)
        assert rec_after_rb is not None and rec_after_rb["error_details"] is None

        # Mark UNKNOWN via fail_tool_execution and verify reconnection refuses redispatch
        repo.fail_tool_execution(tenant_id, exec_id, "Ambiguous outcome", is_ambiguous=True, expected_nonce=nonce1)
    finally:
        _close_repo(repo)

    repo2 = _new_repo(app_url, auth)
    try:
        eng2 = ConversationalExecutionEngine(model_repo=repo2, memory_store=AgentMemoryStore(model_repo=repo2))
        reloaded = await eng2.resume_or_get_plan(tenant_id, plan_id)
        assert reloaded is not None and reloaded.status == PlanStatus.UNKNOWN.value
        with pytest.raises(RuntimeError, match="reconciliation"):
            await eng2.execute_plan(tenant_id=tenant_id, plan_id=plan_id)
    finally:
        _cleanup_tenant(repo2, tenant_id)
        _close_repo(repo2)


@pytest.mark.asyncio
async def test_04_multi_step_dependency_recovery_without_repeating_completed_steps(
    pg_env: Tuple[str, str, PrincipalAuthenticator],
) -> None:
    app_url, _, auth = pg_env
    tenant_id = f"t_3h3_{uuid.uuid4().hex[:8]}"
    agent_id = "agent_rec"
    req_tok = _mint_token(sub="req_rec", tenant_id=tenant_id, permissions=["agent:write", "tool:execute", "tool:request"])
    appr_tok = _mint_token(sub="appr_rec", tenant_id=tenant_id, permissions=["tool:approve"])

    counters = {"delegate": 0, "mcp": 0, "n8n": 0}
    should_fail_mcp = {"flag": True}

    class _Orch:
        async def delegate_task(self, **kwargs: Any) -> Dict[str, Any]:
            counters["delegate"] += 1
            return {"delegation_id": "del_1", "status": "COMPLETED", "output": {"summary": "brief_ok"}}

    class _N8N:
        async def trigger_workflow_async(self, **kwargs: Any) -> Dict[str, Any]:
            counters["n8n"] += 1
            return {"status": "accepted", "workflow_id": kwargs["workflow_id"]}

    def _mcp_handler(note: str = "") -> Dict[str, Any]:
        counters["mcp"] += 1
        if should_fail_mcp["flag"]:
            raise RuntimeError("Transient MCP failure")
        return {"echoed": note}

    repo1 = _new_repo(app_url, auth)
    try:
        _seed_agent(repo1, tenant_id, agent_id)
        registry = TenantScopedMCPRegistry()
        registry.register_server_tools(
            tenant_id=tenant_id,
            server_id="srv_rec",
            tools={"echo_rec": {"description": "echo", "risk_level": "read_only", "handler": _mcp_handler}},
        )
        mcp_bridge = MCPToolBridge(registry=registry, enabled_tools={"echo_rec"})
        eng1 = ConversationalExecutionEngine(
            model_repo=repo1,
            mcp_bridge=mcp_bridge,
            media_coordinator=IsolatedMediaCoordinator(model_repo=repo1),
            multi_agent_orchestrator=_Orch(),
            memory_store=AgentMemoryStore(model_repo=repo1),
            n8n_bridge=_N8N(),
        )
        created = await eng1.analyze_and_plan(
            tenant_id=tenant_id,
            agent_id=agent_id,
            session_id="s_rec",
            user_message="Full 5-step pipeline",
            request_token=req_tok,
            explicit_steps=[
                {"step_id": "s_mem", "step_type": StepType.MEMORY_OP.value, "params": {"op": "put", "key": "k", "value": {"a": 1}}},
                {"step_id": "s_del", "step_type": StepType.DELEGATE_AGENT.value, "depends_on": ["s_mem"], "params": {"task_prompt": "prep"}},
                {"step_id": "s_mcp", "step_type": StepType.MCP_TOOL.value, "depends_on": ["s_del"], "params": {"tool_name": "echo_rec", "arguments": {"note": "$step.s_del.output.summary"}}},
                {"step_id": "s_media", "step_type": StepType.MEDIA_WORKFLOW.value, "depends_on": ["s_mcp"], "params": {"title": "Rec Clip", "scenes": [{"prompt": "Sky", "duration_seconds": 1.0}], "execute_render": False}},
                {"step_id": "s_n8n", "step_type": StepType.N8N_WORKFLOW.value, "depends_on": ["s_media"], "params": {"workflow_id": "wf_rec", "risk_level": "medium"}},
            ],
        )
        plan_id = created["plan"]["plan_id"]
        await eng1.approve_plan(tenant_id=tenant_id, plan_id=plan_id, approved_by="appr_rec", approval_token=appr_tok)
        failed = await eng1.execute_plan(tenant_id=tenant_id, plan_id=plan_id, request_token=req_tok)
        assert failed.status == PlanStatus.FAILED.value
        assert failed.steps[0].status == StepStatus.COMPLETED.value
        assert failed.steps[1].status == StepStatus.COMPLETED.value
        assert failed.steps[2].status == StepStatus.FAILED.value
        assert counters["delegate"] == 1
    finally:
        _close_repo(repo1)

    # Reconnect and resume: completed steps 1 & 2 must NOT re-execute
    should_fail_mcp["flag"] = False
    repo2 = _new_repo(app_url, auth)
    try:
        registry2 = TenantScopedMCPRegistry()
        registry2.register_server_tools(
            tenant_id=tenant_id,
            server_id="srv_rec",
            tools={"echo_rec": {"description": "echo", "risk_level": "read_only", "handler": _mcp_handler}},
        )
        eng2 = ConversationalExecutionEngine(
            model_repo=repo2,
            mcp_bridge=MCPToolBridge(registry=registry2, enabled_tools={"echo_rec"}),
            media_coordinator=IsolatedMediaCoordinator(model_repo=repo2),
            multi_agent_orchestrator=_Orch(),
            memory_store=AgentMemoryStore(model_repo=repo2),
            n8n_bridge=_N8N(),
        )
        auth_cfg = AuthorizedAgentConfig(
            tenant_id=tenant_id,
            agent_id=agent_id,
            name="Rec Agent",
            model_id="openrouter/gpt-4o-mini",
            credential_mode="CENTRAL",
            system_prompt="Helpful",
            n8n_workflows=("wf_rec",),
            n8n_workflow_policies={"wf_rec": N8NWorkflowPolicy(workflow_id="wf_rec", enabled=True, risk_level="medium")},
        )
        resumed = await eng2.execute_plan(tenant_id=tenant_id, plan_id=plan_id, authorized_config=auth_cfg, request_token=req_tok)
        assert resumed.status == PlanStatus.COMPLETED.value
        assert all(s.status == StepStatus.COMPLETED.value for s in resumed.steps)
        assert counters["delegate"] == 1  # NOT repeated
        assert counters["n8n"] == 1
    finally:
        _cleanup_tenant(repo2, tenant_id)
        _close_repo(repo2)


def test_05_rls_cross_tenant_isolation_and_http_endpoints(
    pg_env: Tuple[str, str, PrincipalAuthenticator],
) -> None:
    app_url, _, auth = pg_env
    tenant_a = f"t_3h3_{uuid.uuid4().hex[:8]}"
    tenant_b = f"t_3h3_{uuid.uuid4().hex[:8]}"
    agent_id = "agent_http"
    tok_req_a = _mint_token(sub="u_req_a", tenant_id=tenant_a, permissions=["agent:read", "agent:write", "tool:execute", "tool:request"])
    tok_appr_a = _mint_token(sub="u_appr_a", tenant_id=tenant_a, permissions=["tool:approve"])
    tok_b = _mint_token(sub="u_b", tenant_id=tenant_b, permissions=["agent:read", "agent:write", "tool:approve"])

    repo = _new_repo(app_url, auth)
    try:
        _seed_agent(repo, tenant_a, agent_id)
        _seed_agent(repo, tenant_b, agent_id)
        app = create_control_plane_app(deps=ControlPlaneDependencies(model_repo=repo, authenticator=auth, strict_mode=False))
        client = TestClient(app)

        # Create session & plan via HTTP
        h_a = {"Authorization": f"Bearer {tok_req_a}"}
        h_appr = {"Authorization": f"Bearer {tok_appr_a}"}
        h_b = {"Authorization": f"Bearer {tok_b}"}

        s_res = client.post("/api/v1/text/sessions", headers=h_a, json={"agent_id": agent_id})
        assert s_res.status_code == 200
        sid = s_res.json()["session"]["session_id"]

        p_res = client.post(
            f"/api/v1/text/sessions/{sid}/plan",
            headers=h_a,
            json={
                "message": "Save note and render clip",
                "idempotency_key": "http-pg-1",
                "steps": [
                    {"step_id": "s1", "step_type": "memory_op", "params": {"op": "put", "key": "k1", "value": {"ok": True}}},
                    {"step_id": "s2", "step_type": "media_workflow", "depends_on": ["s1"], "params": {"title": "HTTP PG", "scenes": [{"prompt": "Sun", "duration_seconds": 1.0}], "execute_render": False}},
                ],
            },
        )
        assert p_res.status_code == 200
        pid = p_res.json()["plan"]["plan_id"]

        # Cross-tenant denied by RLS + auth
        assert client.get(f"/api/v1/text/sessions/{sid}/plans/{pid}", headers=h_b).status_code in (403, 404)

        # Approve & execute
        ap_res = client.post(f"/api/v1/text/sessions/{sid}/plans/{pid}/approve", headers=h_appr, json={"decision": "approve"})
        assert ap_res.status_code == 200
        ex_res = client.post(f"/api/v1/text/sessions/{sid}/plans/{pid}/execute", headers=h_a, json={})
        assert ex_res.status_code == 200
        assert ex_res.json()["plan"]["status"] == "COMPLETED"
    finally:
        _cleanup_tenant(repo, tenant_a)
        _cleanup_tenant(repo, tenant_b)
        _close_repo(repo)
