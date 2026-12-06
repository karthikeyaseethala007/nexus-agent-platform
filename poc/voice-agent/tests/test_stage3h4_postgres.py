"""Stage 3H.4.1 — Real PostgreSQL-Backed Agent Execution, Model Manager & Delegation Verification.

Connects ONLY to the isolated scratch PostgreSQL 16 instance on 127.0.0.1:5433
(database `nexus_integration_test`) via `NEXUS_DB_TEST_URL` and `NEXUS_DB_TEST_MAINT_URL`.
Never falls back to operational Nexus databases and fails closed if unconfigured.
Only the external LLM provider HTTP boundary is mocked via BaseProviderAdapter.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import jwt
import pytest
from fastapi.testclient import TestClient

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None  # type: ignore

from src.core.agent_workspace import AgentMemoryStore
from src.core.auth import PrincipalAuthenticator
from src.core.conversational_execution import (
    ConversationalExecutionEngine,
    PlanStatus,
    StepStatus,
    StepType,
)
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
from src.core.model_persistence import PostgresModelRepository
from src.web.server import ControlPlaneDependencies, create_control_plane_app

_TEST_SECRET = "stage3h41-pg-signing-key-material-32-bytes-min!"
_EPHEMERAL_TEST_KEK = os.urandom(32)
_DUMMY_CREDENTIAL = "sk-or-pg-ephemeral-secret-never-store"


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


def _mint_token(*, sub: str, tenant_id: str, permissions: List[str]) -> str:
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
        cur.execute("DELETE FROM model_usage_ledger WHERE tenant_id = %s;", (tenant_id,))
        cur.execute("DELETE FROM model_tool_executions WHERE tenant_id = %s;", (tenant_id,))
        cur.execute("DELETE FROM control_agents WHERE tenant_id = %s;", (tenant_id,))


class _DeterministicExternalAdapter(BaseProviderAdapter):
    """Mocks ONLY the external provider HTTP call; all ModelManager & PG logic is real."""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.fail_models: set[str] = set()
        self.timeout_models: set[str] = set()
        self.fail_prompts: set[str] = set()

    async def execute_chat(self, request: ChatRequest, model_meta: ModelMetadata, credential: str) -> ChatResponse:
        last_user = next((m["content"] for m in reversed(request.messages) if m["role"] == "user"), "")
        self.calls.append({"model_id": model_meta.model_id, "agent_id": request.agent_id, "prompt": last_user})
        if model_meta.model_id in self.timeout_models:
            raise ProviderTimeoutError(f"Upstream timeout for {model_meta.model_id}")
        if model_meta.model_id in self.fail_models:
            raise ProviderResponseError(f"Upstream 502 for {model_meta.model_id}")
        if last_user in self.fail_prompts:
            raise RuntimeError(f"Deterministic failure for prompt '{last_user}'")
        return ChatResponse(
            content=f"[{model_meta.model_id}] {last_user[:80]}",
            model_id=model_meta.model_id,
            provider=model_meta.provider.value,
            usage=TokenUsage(prompt_tokens=24, completion_tokens=16, total_tokens=40),
            cost_usd=0.0032,
            request_id=request.request_id,
            credential_mode="CENTRAL",
        )


def _seed_agent_and_models(
    repo: PostgresModelRepository,
    tenant_id: str,
    agent_id: str,
    *,
    model_id: str = "openrouter/gpt-4o-mini",
    fallback_models: Optional[List[str]] = None,
) -> None:
    repo.create_agent(
        tenant_id,
        {
            "agent_id": agent_id,
            "name": f"Agent {agent_id}",
            "model_id": model_id,
            "credential_mode": "CENTRAL",
            "system_prompt": "You are a Nexus PostgreSQL-verified agent.",
            "enabled": True,
            "voice_config": {"fallback_models": list(fallback_models or [])},
        },
    )


def _build_mm(repo: PostgresModelRepository, adapter: _DeterministicExternalAdapter) -> ModelManager:
    mm = ModelManager(
        persistence=repo,
        central_openrouter_key_resolver=lambda: _DUMMY_CREDENTIAL,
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
async def test_01_real_agent_turn_persistence_and_no_repeat_on_resume(
    pg_env: Tuple[str, str, PrincipalAuthenticator],
) -> None:
    """Scenario A: Real agent_turn persists in PG, survives reconstruction, and is not repeated."""
    app_url, _, auth = pg_env
    tenant_id = f"t_3h4_{uuid.uuid4().hex[:8]}"
    agent_id = "agent_turn_pg"
    adapter = _DeterministicExternalAdapter()

    repo1 = _new_repo(app_url, auth)
    try:
        _seed_agent_and_models(repo1, tenant_id, agent_id)
        mm1 = _build_mm(repo1, adapter)
        eng1 = ConversationalExecutionEngine(
            model_repo=repo1,
            model_manager=mm1,
            memory_store=AgentMemoryStore(model_repo=repo1),
        )
        created = await eng1.analyze_and_plan(
            tenant_id=tenant_id,
            agent_id=agent_id,
            session_id="sess_a",
            user_message="Run real agent turn",
            explicit_steps=[{"step_id": "s1", "step_type": StepType.AGENT_TURN.value, "params": {"prompt": "Hello PG"}}],
        )
        plan_id = created["plan"]["plan_id"]
        done = await eng1.execute_plan(tenant_id=tenant_id, plan_id=plan_id)
        assert done.status == PlanStatus.COMPLETED.value
        assert done.steps[0].status == StepStatus.COMPLETED.value
        assert done.steps[0].result["content"].startswith("[openrouter/gpt-4o-mini]")
        assert len(adapter.calls) == 1
    finally:
        _close_repo(repo1)

    # Reconstruct repository, ModelManager, and engine; verify recovery without re-execution
    repo2 = _new_repo(app_url, auth)
    try:
        mm2 = _build_mm(repo2, adapter)
        eng2 = ConversationalExecutionEngine(
            model_repo=repo2,
            model_manager=mm2,
            memory_store=AgentMemoryStore(model_repo=repo2),
        )
        reloaded = await eng2.resume_or_get_plan(tenant_id, plan_id)
        assert reloaded is not None
        assert reloaded.status == PlanStatus.COMPLETED.value
        assert reloaded.steps[0].result["content"].startswith("[openrouter/gpt-4o-mini]")
        resumed = await eng2.execute_plan(tenant_id=tenant_id, plan_id=plan_id)
        assert resumed.status == PlanStatus.COMPLETED.value
        assert len(adapter.calls) == 1  # NOT re-executed
    finally:
        _cleanup_tenant(repo2, tenant_id)
        _close_repo(repo2)


@pytest.mark.asyncio
async def test_02_model_usage_metadata_fallback_and_no_credential_leak(
    pg_env: Tuple[str, str, PrincipalAuthenticator],
) -> None:
    """Scenario B: Model selection, fallback, token/cost usage ledger in PG, and no secret leaks."""
    app_url, _, auth = pg_env
    tenant_id = f"t_3h4_{uuid.uuid4().hex[:8]}"
    agent_id = "agent_fb_pg"
    adapter = _DeterministicExternalAdapter()
    adapter.fail_models.add("openrouter/gpt-4o-mini")

    repo1 = _new_repo(app_url, auth)
    try:
        _seed_agent_and_models(
            repo1,
            tenant_id,
            agent_id,
            model_id="openrouter/gpt-4o-mini",
            fallback_models=["openrouter/claude-3.5-sonnet"],
        )
        mm1 = _build_mm(repo1, adapter)
        eng1 = ConversationalExecutionEngine(
            model_repo=repo1,
            model_manager=mm1,
            memory_store=AgentMemoryStore(model_repo=repo1),
        )
        created = await eng1.analyze_and_plan(
            tenant_id=tenant_id,
            agent_id=agent_id,
            session_id="sess_b",
            user_message="Fallback test",
            explicit_steps=[{"step_id": "s1", "step_type": StepType.AGENT_TURN.value, "params": {"prompt": "Use fallback"}}],
        )
        plan_id = created["plan"]["plan_id"]
        done = await eng1.execute_plan(tenant_id=tenant_id, plan_id=plan_id)
        assert done.status == PlanStatus.COMPLETED.value
        assert done.steps[0].result["model_id"] == "openrouter/claude-3.5-sonnet"
        assert done.total_tokens == 40
        assert done.actual_cost_usd > 0
        expected_cost = done.actual_cost_usd
    finally:
        _close_repo(repo1)

    repo2 = _new_repo(app_url, auth)
    try:
        usage_rows = repo2.query_tenant_usage(tenant_id)
        assert len(usage_rows) >= 1
        row = usage_rows[-1]
        assert row["tenant_id"] == tenant_id
        assert row["agent_id"] == agent_id
        assert row["model_id"] == "openrouter/claude-3.5-sonnet"
        assert row["total_tokens"] == 40
        assert float(row["cost_usd"]) == pytest.approx(expected_cost)

        eng2 = ConversationalExecutionEngine(model_repo=repo2, memory_store=AgentMemoryStore(model_repo=repo2))
        reloaded = await eng2.resume_or_get_plan(tenant_id, plan_id)
        assert reloaded is not None
        assert _DUMMY_CREDENTIAL not in json.dumps(reloaded.to_dict())
    finally:
        _cleanup_tenant(repo2, tenant_id)
        _close_repo(repo2)


@pytest.mark.asyncio
async def test_03_specialist_delegation_durability_and_cross_tenant_rejection(
    pg_env: Tuple[str, str, PrincipalAuthenticator],
) -> None:
    """Scenario C: Real MultiAgentOrchestrator delegation persists in PG, survives restart, rejects cross-tenant."""
    app_url, _, auth = pg_env
    tenant_a = f"t_3h4_{uuid.uuid4().hex[:8]}"
    tenant_b = f"t_3h4_{uuid.uuid4().hex[:8]}"
    adapter = _DeterministicExternalAdapter()

    repo1 = _new_repo(app_url, auth)
    try:
        _seed_agent_and_models(repo1, tenant_a, "lead_pg", model_id="openrouter/gpt-4o-mini")
        _seed_agent_and_models(repo1, tenant_a, "spec_pg", model_id="openrouter/claude-3.5-sonnet")
        _seed_agent_and_models(repo1, tenant_b, "spec_b", model_id="openrouter/gpt-4o-mini")

        mm1 = _build_mm(repo1, adapter)
        eng1 = ConversationalExecutionEngine(
            model_repo=repo1,
            model_manager=mm1,
            memory_store=AgentMemoryStore(model_repo=repo1),
        )
        created = await eng1.analyze_and_plan(
            tenant_id=tenant_a,
            agent_id="lead_pg",
            session_id="sess_c",
            user_message="Delegate to specialist",
            explicit_steps=[
                {
                    "step_id": "s_del",
                    "step_type": StepType.DELEGATE_AGENT.value,
                    "params": {"specialist_agent_id": "spec_pg", "task_prompt": "Analyze schema"},
                }
            ],
        )
        plan_id = created["plan"]["plan_id"]
        done = await eng1.execute_plan(tenant_id=tenant_a, plan_id=plan_id)
        assert done.status == PlanStatus.COMPLETED.value
        assert done.steps[0].result["output"]["model_id"] == "openrouter/claude-3.5-sonnet"
        assert len(adapter.calls) == 1
    finally:
        _close_repo(repo1)

    repo2 = _new_repo(app_url, auth)
    try:
        mm2 = _build_mm(repo2, adapter)
        eng2 = ConversationalExecutionEngine(
            model_repo=repo2,
            model_manager=mm2,
            memory_store=AgentMemoryStore(model_repo=repo2),
        )
        reloaded = await eng2.resume_or_get_plan(tenant_a, plan_id)
        assert reloaded is not None and reloaded.status == PlanStatus.COMPLETED.value
        await eng2.execute_plan(tenant_id=tenant_a, plan_id=plan_id)
        assert len(adapter.calls) == 1  # Specialist NOT repeated

        # Cross-tenant delegation rejected (spec_b belongs to tenant_b, not tenant_a)
        bad_del = await eng2.analyze_and_plan(
            tenant_id=tenant_a,
            agent_id="lead_pg",
            session_id="sess_c_bad",
            user_message="Cross-tenant delegate",
            explicit_steps=[
                {"step_id": "s_del", "step_type": StepType.DELEGATE_AGENT.value, "params": {"specialist_agent_id": "spec_b", "task_prompt": "Nope"}}
            ],
        )
        bad_res = await eng2.execute_plan(tenant_id=tenant_a, plan_id=bad_del["plan"]["plan_id"])
        assert bad_res.status == PlanStatus.FAILED.value
    finally:
        _cleanup_tenant(repo2, tenant_a)
        _cleanup_tenant(repo2, tenant_b)
        _close_repo(repo2)


@pytest.mark.asyncio
async def test_04_ambiguous_provider_timeout_unknown_and_no_redispatch(
    pg_env: Tuple[str, str, PrincipalAuthenticator],
) -> None:
    """Scenario D: Provider timeout -> UNKNOWN in PG, survives restart, refuses re-dispatch."""
    app_url, _, auth = pg_env
    tenant_id = f"t_3h4_{uuid.uuid4().hex[:8]}"
    agent_id = "agent_to_pg"
    adapter = _DeterministicExternalAdapter()
    adapter.timeout_models.add("openrouter/gpt-4o-mini")

    repo1 = _new_repo(app_url, auth)
    try:
        _seed_agent_and_models(repo1, tenant_id, agent_id)
        mm1 = _build_mm(repo1, adapter)
        eng1 = ConversationalExecutionEngine(
            model_repo=repo1,
            model_manager=mm1,
            memory_store=AgentMemoryStore(model_repo=repo1),
        )
        created = await eng1.analyze_and_plan(
            tenant_id=tenant_id,
            agent_id=agent_id,
            session_id="sess_d",
            user_message="Timeout plan",
            explicit_steps=[{"step_id": "s1", "step_type": StepType.AGENT_TURN.value, "params": {"prompt": "Ambiguous"}}],
        )
        plan_id = created["plan"]["plan_id"]
        res = await eng1.execute_plan(tenant_id=tenant_id, plan_id=plan_id)
        assert res.status == PlanStatus.UNKNOWN.value
        rec = repo1.get_tool_execution_record(tenant_id, eng1._exec_id(plan_id))
        assert rec is not None and rec["status"] == "UNKNOWN" and rec["reconciliation_required"] is True
        calls_before = len(adapter.calls)
    finally:
        _close_repo(repo1)

    adapter.timeout_models.clear()
    repo2 = _new_repo(app_url, auth)
    try:
        eng2 = ConversationalExecutionEngine(
            model_repo=repo2,
            model_manager=_build_mm(repo2, adapter),
            memory_store=AgentMemoryStore(model_repo=repo2),
        )
        reloaded = await eng2.resume_or_get_plan(tenant_id, plan_id)
        assert reloaded is not None and reloaded.status == PlanStatus.UNKNOWN.value
        with pytest.raises(RuntimeError, match="reconciliation"):
            await eng2.execute_plan(tenant_id=tenant_id, plan_id=plan_id)
        assert len(adapter.calls) == calls_before
    finally:
        _cleanup_tenant(repo2, tenant_id)
        _close_repo(repo2)


@pytest.mark.asyncio
async def test_05_failure_retry_cancellation_rejection_cost_limit_and_approvals(
    pg_env: Tuple[str, str, PrincipalAuthenticator],
) -> None:
    """Scenario E: Determinate FAILED retry uses new attempt ID without repeating step 1; rejection & cost limits enforced."""
    app_url, _, auth = pg_env
    tenant_id = f"t_3h4_{uuid.uuid4().hex[:8]}"
    agent_id = "agent_retry_pg"
    adapter = _DeterministicExternalAdapter()
    adapter.fail_prompts.add("step2_fail")

    req_tok = _mint_token(sub="req_e", tenant_id=tenant_id, permissions=["agent:write", "tool:execute", "tool:request"])
    appr_tok = _mint_token(sub="appr_e", tenant_id=tenant_id, permissions=["tool:approve"])

    repo1 = _new_repo(app_url, auth)
    try:
        _seed_agent_and_models(repo1, tenant_id, agent_id)
        eng1 = ConversationalExecutionEngine(
            model_repo=repo1,
            model_manager=_build_mm(repo1, adapter),
            memory_store=AgentMemoryStore(model_repo=repo1),
        )

        # Cost limit rejected
        with pytest.raises(ValueError, match="exceeds configured limit"):
            await eng1.analyze_and_plan(
                tenant_id=tenant_id,
                agent_id=agent_id,
                session_id="sess_e_cost",
                user_message="Too costly",
                cost_limit_usd=0.01,
                explicit_steps=[{"step_id": "s1", "step_type": StepType.AGENT_TURN.value, "params": {"prompt": "Hi"}, "estimated_cost_usd": 0.50}],
            )

        # 2-step plan: step 1 succeeds, step 2 fails deterministically
        created = await eng1.analyze_and_plan(
            tenant_id=tenant_id,
            agent_id=agent_id,
            session_id="sess_e_retry",
            user_message="Retryable plan",
            request_token=req_tok,
            explicit_steps=[
                {"step_id": "s1", "step_type": StepType.AGENT_TURN.value, "params": {"prompt": "step1_ok"}, "requires_approval": True},
                {"step_id": "s2", "step_type": StepType.AGENT_TURN.value, "depends_on": ["s1"], "params": {"prompt": "step2_fail"}},
            ],
        )
        plan_id = created["plan"]["plan_id"]
        blocked = await eng1.execute_plan(tenant_id=tenant_id, plan_id=plan_id, request_token=req_tok)
        assert blocked.status == PlanStatus.AWAITING_APPROVAL.value

        await eng1.approve_plan(tenant_id=tenant_id, plan_id=plan_id, approved_by="appr_e", approval_token=appr_tok)
        failed = await eng1.execute_plan(tenant_id=tenant_id, plan_id=plan_id, request_token=req_tok)
        assert failed.status == PlanStatus.FAILED.value
        assert failed.steps[0].status == StepStatus.COMPLETED.value
        assert failed.steps[1].status == StepStatus.FAILED.value
        assert [c["prompt"] for c in adapter.calls] == ["step1_ok", "step2_fail"]

        # Rejection plan cannot execute
        rej_plan = await eng1.analyze_and_plan(
            tenant_id=tenant_id,
            agent_id=agent_id,
            session_id="sess_e_rej",
            user_message="Reject plan",
            request_token=req_tok,
            explicit_steps=[{"step_id": "s1", "step_type": StepType.AGENT_TURN.value, "params": {"prompt": "step1_ok"}, "requires_approval": True}],
        )
        rej_id = rej_plan["plan"]["plan_id"]
        await eng1.approve_plan(tenant_id=tenant_id, plan_id=rej_id, approved_by="appr_e", decision="reject", approval_token=appr_tok)
    finally:
        _close_repo(repo1)

    adapter.fail_prompts.clear()
    repo2 = _new_repo(app_url, auth)
    try:
        eng2 = ConversationalExecutionEngine(
            model_repo=repo2,
            model_manager=_build_mm(repo2, adapter),
            memory_store=AgentMemoryStore(model_repo=repo2),
        )
        resumed = await eng2.execute_plan(tenant_id=tenant_id, plan_id=plan_id, request_token=req_tok)
        assert resumed.status == PlanStatus.COMPLETED.value
        assert resumed.attempt == 2
        assert [c["prompt"] for c in adapter.calls] == ["step1_ok", "step2_fail", "step2_fail"]  # step1 NOT repeated

        with pytest.raises(ValueError, match="cancelled"):
            await eng2.execute_plan(tenant_id=tenant_id, plan_id=rej_id, request_token=req_tok)
    finally:
        _cleanup_tenant(repo2, tenant_id)
        _close_repo(repo2)


def test_06_tenant_isolation_and_http_endpoints_postgres(
    pg_env: Tuple[str, str, PrincipalAuthenticator],
) -> None:
    """Scenario F: RLS & FastAPI endpoints isolate plans, usage, and delegations across tenants."""
    app_url, _, auth = pg_env
    tenant_a = f"t_3h4_{uuid.uuid4().hex[:8]}"
    tenant_b = f"t_3h4_{uuid.uuid4().hex[:8]}"
    adapter = _DeterministicExternalAdapter()

    tok_a = _mint_token(sub="u_a", tenant_id=tenant_a, permissions=["agent:read", "agent:write", "tool:execute", "tool:request"])
    tok_b = _mint_token(sub="u_b", tenant_id=tenant_b, permissions=["agent:read", "agent:write", "tool:approve"])

    repo = _new_repo(app_url, auth)
    try:
        _seed_agent_and_models(repo, tenant_a, "agent_http_pg")
        _seed_agent_and_models(repo, tenant_b, "agent_http_pg")
        mm = _build_mm(repo, adapter)
        app = create_control_plane_app(
            deps=ControlPlaneDependencies(model_repo=repo, model_manager=mm, authenticator=auth, strict_mode=False)
        )
        client = TestClient(app)

        s_res = client.post("/api/v1/text/sessions", headers={"Authorization": f"Bearer {tok_a}"}, json={"agent_id": "agent_http_pg"})
        assert s_res.status_code == 200
        sid = s_res.json()["session"]["session_id"]

        p_res = client.post(
            f"/api/v1/text/sessions/{sid}/plan",
            headers={"Authorization": f"Bearer {tok_a}"},
            json={"message": "Agent turn", "steps": [{"step_id": "s1", "step_type": "agent_turn", "params": {"prompt": "HTTP PG"}}]},
        )
        assert p_res.status_code == 200
        pid = p_res.json()["plan"]["plan_id"]

        # Cross-tenant HTTP denied
        assert client.get(f"/api/v1/text/sessions/{sid}/plans/{pid}", headers={"Authorization": f"Bearer {tok_b}"}).status_code in (403, 404)
        assert client.post(f"/api/v1/text/sessions/{sid}/plans/{pid}/execute", headers={"Authorization": f"Bearer {tok_b}"}, json={}).status_code in (403, 404)

        ex_res = client.post(f"/api/v1/text/sessions/{sid}/plans/{pid}/execute", headers={"Authorization": f"Bearer {tok_a}"}, json={})
        assert ex_res.status_code == 200
        assert ex_res.json()["plan"]["status"] == "COMPLETED"

        # Tenant B cannot see Tenant A usage ledger rows under RLS
        assert repo.query_tenant_usage(tenant_b) == []
        assert len(repo.query_tenant_usage(tenant_a)) == 1
    finally:
        _cleanup_tenant(repo, tenant_a)
        _cleanup_tenant(repo, tenant_b)
        _close_repo(repo)
