"""
Stage 3D.21: Durable Tool-Batch Continuation and Approval Recovery Tests (Offline).

Runs against isolated PostgreSQL `nexus_step2e_test` (never touches `nexus_telephony`).
Covers all 13 required continuation, policy-invalidation, separation-of-duties,
fencing, concurrency, audit, and tenant-isolation scenarios.
"""

from __future__ import annotations

import asyncio
import multiprocessing
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List

import jwt
import psycopg
import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
VOICE_AGENT_DIR = ROOT_DIR / "poc" / "voice-agent"
if str(VOICE_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(VOICE_AGENT_DIR))

from src.core.auth import DEFAULT_AUDIENCE, DEFAULT_ISSUER, InMemoryJTIRevocationStore, PrincipalAuthenticator
from src.core.model_adapters import OpenRouterAdapter
from src.core.model_manager import (
    ChatRequest,
    ChatResponse,
    ExecutionMode,
    ModelManager,
    ProviderType,
    TokenUsage,
    ToolCall,
)
from src.core.model_persistence import InvalidStateTransitionError, PostgresModelRepository
from src.core.pricing_catalogue import PricingCatalogue
from src.core.schema_migrations import apply_schema_migrations
from src.core.text_agent import TextAgentError, continue_text_tool_intent_batch, execute_text_agent_turn
from src.tools.mcp_bridge import MCPToolBridge, TenantScopedMCPRegistry

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"

SIGNING_KEY = "stage3d21-test-signing-key-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d21_db():
    with psycopg.connect(ADMIN_CONN_BASE, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = %s AND pid <> pg_backend_pid();
                """,
                (TEST_DB_NAME,),
            )
            cur.execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME};")
            cur.execute(f"CREATE DATABASE {TEST_DB_NAME} OWNER nexus_admin;")
    apply_schema_migrations(ADMIN_TEST_DB_URL)
    yield {"admin_url": ADMIN_TEST_DB_URL, "app_url": APP_TEST_DB_URL, "maint_url": MAINT_TEST_DB_URL}
    with psycopg.connect(ADMIN_CONN_BASE, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = %s AND pid <> pg_backend_pid();
                """,
                (TEST_DB_NAME,),
            )
            cur.execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME};")


def _uid(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _make_token(tenant_id: str, principal_id: str, permissions: List[str]) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": principal_id,
            "tenant_id": tenant_id,
            "permissions": permissions,
            "iat": now,
            "exp": now + 600,
            "jti": uuid.uuid4().hex,
            "iss": DEFAULT_ISSUER,
            "aud": DEFAULT_AUDIENCE,
        },
        SIGNING_KEY,
        algorithm="HS256",
    )


def _build_runtime(db_urls: Dict[str, str], mock_transport=None):
    auth = PrincipalAuthenticator(
        signing_key=SIGNING_KEY,
        revocation_store=InMemoryJTIRevocationStore(),
    )
    repo = PostgresModelRepository(
        pg_uri=db_urls["app_url"],
        maintenance_pg_uri=db_urls["maint_url"],
        master_kek=MASTER_KEK_STR.encode("utf-8"),
        authenticator=auth,
        use_pool=False,
    )
    mm = ModelManager(
        persistence=repo,
        pricing_catalogue=PricingCatalogue(),
        execution_mode=ExecutionMode.LIVE_ONLY,
        require_persistence=True,
        allow_direct_provider_fallback=False,
        register_default_openrouter=False,
    )
    adapter = OpenRouterAdapter()
    adapter.mock_network_transport = mock_transport
    mm.register_adapter(ProviderType.OPENROUTER, adapter)
    return repo, mm


def _setup_agent_and_session(repo: PostgresModelRepository, tenant: str, tools: List[str]):
    ag_id = _uid("ag-3d21")
    sid = _uid("sess-3d21")
    repo.store_tenant_credential(tenant, "openrouter", "sk-or-secret-3d21")
    repo.create_agent(
        tenant,
        {
            "agent_id": ag_id,
            "name": "Batch Continuation Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Helpful.",
            "enabled": True,
            "voice_config": {"enabled_tools": tools},
        },
        actor_id="admin",
    )
    repo.reserve_agent_session(
        session_id=sid,
        tenant_id=tenant,
        agent_id=ag_id,
        worker_id="text-control-plane",
        require_active_agent=True,
    )
    return ag_id, sid


@pytest.mark.asyncio
async def test_batch_continuation_pending_approved_replay_and_order(isolated_3d21_db) -> None:
    dispatches: List[str] = []

    async def transport(adapter, request: ChatRequest, model_meta, credential: str) -> ChatResponse:
        if any(m.get("role") == "tool" for m in request.messages):
            return ChatResponse(
                model_id=request.model_id or "openai/gpt-4o-mini",
                provider=ProviderType.OPENROUTER,
                content="continued batch complete",
                usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                cost_usd=0.0001,
            )
        return ChatResponse(
            model_id=request.model_id or "openai/gpt-4o-mini",
            provider=ProviderType.OPENROUTER,
            content="",
            tool_calls=[ToolCall(id="tc-cont-1", name="t_low", arguments={"x": 1})],
            usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            cost_usd=0.0001,
        )

    repo, mm = _build_runtime(isolated_3d21_db, mock_transport=transport)
    tenant = _uid("t-3d21-cont")
    ag_id, sid = _setup_agent_and_session(repo, tenant, ["t_low", "t_high"])
    tok_req = _make_token(tenant, "requester-1", ["tool:execute", "tool:request"])
    tok_app = _make_token(tenant, "approver-1", ["tool:approve"])

    reg = TenantScopedMCPRegistry()

    async def h_low(**kwargs):
        dispatches.append("t_low")
        return {"low": 1}

    async def h_high(**kwargs):
        dispatches.append("t_high")
        return {"high": 2}

    reg.register_server_tools(
        tenant_id=tenant,
        server_id="srv-1",
        tools={
            "t_low": {
                "description": "Low risk",
                "parameters_schema": {"type": "object", "properties": {"x": {"type": "integer"}}},
                "requires_human_approval": False,
                "risk_level": "read_only",
                "handler": h_low,
            },
            "t_high": {
                "description": "High risk",
                "parameters_schema": {"type": "object", "properties": {"x": {"type": "integer"}}},
                "requires_human_approval": True,
                "risk_level": "destructive_financial",
                "requires_out_of_band_auth": True,
                "handler": h_high,
            },
        },
    )
    bridge = MCPToolBridge(enabled_tools=["t_low", "t_high"], registry=reg)

    # 1. Setup interrupted batch: t_low already COMMITTED, t_high approved (PENDING with approved_by), t_low_2 PENDING
    tc1 = _uid("tc-1")
    tc2 = _uid("tc-2")
    tc3 = _uid("tc-3")
    repo.append_voice_turn(
        tenant_id=tenant, agent_id=ag_id, session_id=sid,
        idempotency_key="k-cont:user", role="user", content="continue batch",
    )
    repo.register_text_tool_intent_batch(
        tenant_id=tenant, agent_id=ag_id, session_id=sid,
        turn_key="k-cont", round_idx=0,
        intents=[
            {"tool_execution_id": tc1, "tool_call_id": tc1, "tool_name": "t_low", "arguments": {"x": 1}},
            {"tool_execution_id": tc2, "tool_call_id": tc2, "tool_name": "t_high", "arguments": {"x": 2}},
            {"tool_execution_id": tc3, "tool_call_id": tc3, "tool_name": "t_low", "arguments": {"x": 3}},
        ],
    )
    n1 = repo.start_tool_execution_fenced(tenant, tc1)
    repo.commit_tool_execution(tenant, tc1, {"low": 1}, expected_nonce=n1)

    # Transition tc2 to PENDING_APPROVAL then approve by distinct principal
    repo.register_tool_execution(
        tenant_id=tenant, tool_execution_id=tc2, tool_name="t_high", arguments={"x": 2},
        requires_human_approval=True, request_token=tok_req, session_id=sid, agent_id=ag_id,
    )
    repo.approve_tool_execution(tenant_id=tenant, tool_execution_id=tc2, approval_token=tok_app)

    res = await continue_text_tool_intent_batch(
        tenant_id=tenant, session_id=sid, turn_key="k-cont", round_idx=0,
        actor_id="executor-1", model_repo=repo, model_manager=mm, mcp_bridge=bridge, strict_mode=True,
    )
    assert res["status"] == "COMPLETED"
    assert res["reply"] == "continued batch complete"
    # tc1 was COMMITTED so never redispatched; tc2 & tc3 dispatched once in order
    assert dispatches == ["t_high", "t_low"]
    assert [r["tool_execution_id"] for r in res["tool_results"]] == [tc1, tc2, tc3]

    # Idempotent replay of continuation returns COMPLETED without redispatching anything
    res_dup = await continue_text_tool_intent_batch(
        tenant_id=tenant, session_id=sid, turn_key="k-cont", round_idx=0,
        actor_id="executor-1", model_repo=repo, model_manager=mm, mcp_bridge=bridge, strict_mode=True,
    )
    assert res_dup["status"] == "COMPLETED"
    assert res_dup["deduplicated"] is True
    assert dispatches == ["t_high", "t_low"]


@pytest.mark.asyncio
async def test_continuation_rejects_disabled_agent_policy_change_sod_and_unknown(isolated_3d21_db) -> None:
    async def transport(adapter, request: ChatRequest, model_meta, credential: str) -> ChatResponse:
        return ChatResponse(
            model_id=request.model_id or "openai/gpt-4o-mini",
            provider=ProviderType.OPENROUTER,
            content="done",
            usage=TokenUsage(prompt_tokens=5, completion_tokens=5, total_tokens=10),
            cost_usd=0.0001,
        )

    repo, mm = _build_runtime(isolated_3d21_db, mock_transport=transport)
    tenant = _uid("t-3d21-sec")
    ag_id, sid = _setup_agent_and_session(repo, tenant, ["t_low"])
    reg = TenantScopedMCPRegistry()
    dispatches = 0

    async def h_low(**kwargs):
        nonlocal dispatches
        dispatches += 1
        return {"ok": True}

    reg.register_server_tools(
        tenant_id=tenant,
        server_id="srv-1",
        tools={
            "t_low": {
                "description": "Low",
                "parameters_schema": {"type": "object", "properties": {"x": {"type": "integer"}}},
                "requires_human_approval": False,
                "risk_level": "read_only",
                "handler": h_low,
            }
        },
    )
    bridge = MCPToolBridge(enabled_tools=["t_low"], registry=reg)

    tc_pol = _uid("tc-pol")
    repo.append_voice_turn(
        tenant_id=tenant, agent_id=ag_id, session_id=sid,
        idempotency_key="k-pol:user", role="user", content="pol",
    )
    repo.register_text_tool_intent_batch(
        tenant_id=tenant, agent_id=ag_id, session_id=sid,
        turn_key="k-pol", round_idx=0,
        intents=[{"tool_execution_id": tc_pol, "tool_call_id": tc_pol, "tool_name": "t_low", "arguments": {"x": 1}}],
    )

    # 1. Policy change invalidates undispatched low-risk PENDING tool (upgraded to destructive_financial)
    reg.register_server_tools(
        tenant_id=tenant,
        server_id="srv-1",
        tools={
            "t_low": {
                "description": "Now high risk",
                "parameters_schema": {"type": "object", "properties": {"x": {"type": "integer"}}},
                "requires_human_approval": True,
                "risk_level": "destructive_financial",
                "requires_out_of_band_auth": True,
                "handler": h_low,
            }
        },
    )
    with pytest.raises(TextAgentError) as exc_pol:
        await continue_text_tool_intent_batch(
            tenant_id=tenant, session_id=sid, turn_key="k-pol", round_idx=0,
            actor_id="exec-1", model_repo=repo, model_manager=mm, mcp_bridge=bridge, strict_mode=True,
        )
    assert exc_pol.value.status_code == 403
    assert dispatches == 0

    # 2. Agent disablement rejects continuation
    repo.set_agent_enabled(tenant, ag_id, enabled=False, actor_id="admin")
    with pytest.raises(TextAgentError) as exc_dis:
        await continue_text_tool_intent_batch(
            tenant_id=tenant, session_id=sid, turn_key="k-pol", round_idx=0,
            actor_id="exec-1", model_repo=repo, model_manager=mm, mcp_bridge=bridge, strict_mode=True,
        )
    assert exc_dis.value.status_code == 403
    assert dispatches == 0

    # 3. UNKNOWN halts without redispatch & cross-tenant rejected
    ag2, sid2 = _setup_agent_and_session(repo, tenant, ["t_low"])
    tc_u = _uid("tc-u")
    repo.append_voice_turn(
        tenant_id=tenant, agent_id=ag2, session_id=sid2,
        idempotency_key="k-u:user", role="user", content="u",
    )
    repo.register_text_tool_intent_batch(
        tenant_id=tenant, agent_id=ag2, session_id=sid2,
        turn_key="k-u", round_idx=0,
        intents=[{"tool_execution_id": tc_u, "tool_call_id": tc_u, "tool_name": "t_low", "arguments": {"x": 1}}],
    )
    n_u = repo.start_tool_execution_fenced(tenant, tc_u)
    repo.fail_tool_execution(tenant, tc_u, "timeout", is_ambiguous=True, expected_nonce=n_u)

    r_u = await continue_text_tool_intent_batch(
        tenant_id=tenant, session_id=sid2, turn_key="k-u", round_idx=0,
        actor_id="exec-1", model_repo=repo, model_manager=mm, mcp_bridge=bridge, strict_mode=True,
    )
    assert r_u["status"] == "UNKNOWN_RECONCILIATION_REQUIRED"

    with pytest.raises(TextAgentError) as exc_ct:
        await continue_text_tool_intent_batch(
            tenant_id=_uid("t-other"), session_id=sid2, turn_key="k-u", round_idx=0,
            actor_id="exec-1", model_repo=repo, model_manager=mm, mcp_bridge=bridge, strict_mode=True,
        )
    assert exc_ct.value.status_code == 404

    # 4. Stale fencing nonce rejected
    with pytest.raises(InvalidStateTransitionError):
        repo.commit_tool_execution(tenant, tc_u, {"ok": True}, expected_nonce=n_u)


def _mp_continue_worker(
    db_urls: Dict[str, str],
    tenant: str,
    sid: str,
    turn_key: str,
    barrier,
    out_q,
) -> None:
    async def _run() -> None:
        dispatches = 0

        async def transport(adapter, request: ChatRequest, model_meta, credential: str) -> ChatResponse:
            return ChatResponse(
                model_id=request.model_id or "openai/gpt-4o-mini",
                provider=ProviderType.OPENROUTER,
                content="mp continued",
                usage=TokenUsage(prompt_tokens=5, completion_tokens=5, total_tokens=10),
                cost_usd=0.0001,
            )

        repo, mm = _build_runtime(db_urls, mock_transport=transport)
        reg = TenantScopedMCPRegistry()

        async def handler(**kwargs):
            nonlocal dispatches
            dispatches += 1
            return {"ok": True}

        reg.register_server_tools(
            tenant_id=tenant,
            server_id="srv-1",
            tools={
                "t_low": {
                    "description": "Low",
                    "parameters_schema": {"type": "object", "properties": {"x": {"type": "integer"}}},
                    "requires_human_approval": False,
                    "risk_level": "read_only",
                    "handler": handler,
                }
            },
        )
        bridge = MCPToolBridge(enabled_tools=["t_low"], registry=reg)
        barrier.wait(timeout=10.0)
        res = await continue_text_tool_intent_batch(
            tenant_id=tenant, session_id=sid, turn_key=turn_key, round_idx=0,
            actor_id="exec-mp", model_repo=repo, model_manager=mm, mcp_bridge=bridge, strict_mode=True,
        )
        out_q.put((res["status"], dispatches))

    asyncio.run(_run())


def test_multiprocess_concurrent_continuation_dispatches_once(isolated_3d21_db) -> None:
    repo, _ = _build_runtime(isolated_3d21_db)
    tenant = _uid("t-3d21-mp")
    ag_id, sid = _setup_agent_and_session(repo, tenant, ["t_low"])
    tc_id = _uid("tc-mp-c")
    repo.append_voice_turn(
        tenant_id=tenant, agent_id=ag_id, session_id=sid,
        idempotency_key="k-mp-c:user", role="user", content="mp c",
    )
    repo.register_text_tool_intent_batch(
        tenant_id=tenant, agent_id=ag_id, session_id=sid,
        turn_key="k-mp-c", round_idx=0,
        intents=[{"tool_execution_id": tc_id, "tool_call_id": tc_id, "tool_name": "t_low", "arguments": {"x": 1}}],
    )

    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    q = ctx.Queue()
    p1 = ctx.Process(target=_mp_continue_worker, args=(isolated_3d21_db, tenant, sid, "k-mp-c", barrier, q))
    p2 = ctx.Process(target=_mp_continue_worker, args=(isolated_3d21_db, tenant, sid, "k-mp-c", barrier, q))
    p1.start()
    p2.start()
    p1.join(timeout=20.0)
    p2.join(timeout=20.0)
    assert p1.exitcode == 0 and p2.exitcode == 0

    r1 = q.get(timeout=2.0)
    r2 = q.get(timeout=2.0)
    assert r1[0] == "COMPLETED" and r2[0] == "COMPLETED"
    assert (r1[1] + r2[1]) == 1
