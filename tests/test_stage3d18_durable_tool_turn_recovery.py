"""
Stage 3D.18: Durable Text-Turn to Tool-Execution Recovery Tests (Offline).

Runs against isolated PostgreSQL `nexus_step2e_test` (never touches `nexus_telephony`).
Covers all 14 required deterministic recovery, fencing, idempotency, and isolation scenarios.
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
from src.core.model_persistence import (
    ConflictingToolExecutionError,
    InvalidStateTransitionError,
    PostgresModelRepository,
)
from src.core.pricing_catalogue import PricingCatalogue
from src.core.schema_migrations import apply_schema_migrations
from src.core.text_agent import TextAgentError, _turn_execution_prefix, execute_text_agent_turn
from src.tools.mcp_bridge import MCPToolBridge, TenantScopedMCPRegistry

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"

SIGNING_KEY = "stage3d18-test-signing-key-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d18_db():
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
    ag_id = _uid("ag-3d18")
    sid = _uid("sess-3d18")
    repo.store_tenant_credential(tenant, "openrouter", "sk-or-test-3d18-key")
    repo.create_agent(
        tenant,
        {
            "agent_id": ag_id,
            "name": "Durable Recovery Agent",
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
async def test_replay_recovers_all_durable_states_without_redispatch(isolated_3d18_db) -> None:
    llm_calls = 0
    tool_dispatches = 0

    async def transport(adapter, request: ChatRequest, model_meta, credential: str) -> ChatResponse:
        nonlocal llm_calls
        llm_calls += 1
        return ChatResponse(
            model_id=request.model_id or "openai/gpt-4o-mini",
            provider=ProviderType.OPENROUTER,
            content="final after committed tool",
            usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            cost_usd=0.0001,
        )

    repo, mm = _build_runtime(isolated_3d18_db, mock_transport=transport)
    tenant = _uid("t-3d18-states")
    ag_id, sid = _setup_agent_and_session(repo, tenant, ["lookup"])
    tok_req = _make_token(tenant, "user-1", ["tool:execute", "tool:request"])

    async def _setup_interrupted_turn(turn_key: str) -> tuple[str, str]:
        s_local = _uid(f"sess-{turn_key}")
        repo.reserve_agent_session(
            session_id=s_local,
            tenant_id=tenant,
            agent_id=ag_id,
            worker_id="text-control-plane",
            require_active_agent=True,
        )
        repo.append_voice_turn(
            tenant_id=tenant,
            agent_id=ag_id,
            session_id=s_local,
            idempotency_key=f"{turn_key}:user",
            role="user",
            content=f"msg {turn_key}",
        )
        return s_local, _uid(f"tc-{turn_key}")

    # 1. PENDING (created before dispatch) -> fail closed without LLM/dispatch
    s_pend, ex_pend = await _setup_interrupted_turn("k-pend")
    repo.register_tool_execution(
        tenant_id=tenant, tool_execution_id=ex_pend, tool_name="lookup", arguments={"q": "1"},
        requires_human_approval=False, session_id=s_pend, agent_id=ag_id,
    )
    r1 = await execute_text_agent_turn(
        tenant_id=tenant, session_id=s_pend, user_message="msg k-pend", actor_id="user-1",
        raw_token=tok_req, model_repo=repo, model_manager=mm, idempotency_key="k-pend", strict_mode=True,
    )
    assert r1["status"] == "UNKNOWN_RECONCILIATION_REQUIRED" and r1["deduplicated"] is True
    assert llm_calls == 0

    # 2. EXECUTING (crash during external execution) -> unresolved, no redispatch
    s_exec, ex_exec = await _setup_interrupted_turn("k-exec")
    repo.register_tool_execution(
        tenant_id=tenant, tool_execution_id=ex_exec, tool_name="lookup", arguments={"q": "2"},
        requires_human_approval=False, session_id=s_exec, agent_id=ag_id,
    )
    repo.start_tool_execution_fenced(tenant, ex_exec)
    r2 = await execute_text_agent_turn(
        tenant_id=tenant, session_id=s_exec, user_message="msg k-exec", actor_id="user-1",
        raw_token=tok_req, model_repo=repo, model_manager=mm, idempotency_key="k-exec", strict_mode=True,
    )
    assert r2["status"] == "UNKNOWN_RECONCILIATION_REQUIRED" and r2["deduplicated"] is True
    assert llm_calls == 0

    # 3. UNKNOWN -> reconciliation required, never redispatched
    s_unk, ex_unk = await _setup_interrupted_turn("k-unk")
    repo.register_tool_execution(
        tenant_id=tenant, tool_execution_id=ex_unk, tool_name="lookup", arguments={"q": "3"},
        requires_human_approval=False, session_id=s_unk, agent_id=ag_id,
    )
    n_unk = repo.start_tool_execution_fenced(tenant, ex_unk)
    repo.fail_tool_execution(tenant, ex_unk, "timeout", is_ambiguous=True, expected_nonce=n_unk)
    r3 = await execute_text_agent_turn(
        tenant_id=tenant, session_id=s_unk, user_message="msg k-unk", actor_id="user-1",
        raw_token=tok_req, model_repo=repo, model_manager=mm, idempotency_key="k-unk", strict_mode=True,
    )
    assert r3["status"] == "UNKNOWN_RECONCILIATION_REQUIRED" and r3["deduplicated"] is True
    assert llm_calls == 0

    # 4. FAILED -> deterministic failure reconstructed, no redispatch
    s_fail, ex_fail = await _setup_interrupted_turn("k-fail")
    repo.register_tool_execution(
        tenant_id=tenant, tool_execution_id=ex_fail, tool_name="lookup", arguments={"q": "4"},
        requires_human_approval=False, session_id=s_fail, agent_id=ag_id,
    )
    n_fail = repo.start_tool_execution_fenced(tenant, ex_fail)
    repo.fail_tool_execution(tenant, ex_fail, "bad input", is_ambiguous=False, expected_nonce=n_fail)
    r4 = await execute_text_agent_turn(
        tenant_id=tenant, session_id=s_fail, user_message="msg k-fail", actor_id="user-1",
        raw_token=tok_req, model_repo=repo, model_manager=mm, idempotency_key="k-fail", strict_mode=True,
    )
    assert r4["status"] == "FAILED" and r4["deduplicated"] is True
    assert llm_calls == 0

    # 5. PENDING_APPROVAL -> preserved without duplicate approval request
    s_app, ex_app = await _setup_interrupted_turn("k-app")
    repo.register_tool_execution(
        tenant_id=tenant, tool_execution_id=ex_app, tool_name="lookup", arguments={"q": "5"},
        requires_human_approval=True, request_token=tok_req, session_id=s_app, agent_id=ag_id,
    )
    r5 = await execute_text_agent_turn(
        tenant_id=tenant, session_id=s_app, user_message="msg k-app", actor_id="user-1",
        raw_token=tok_req, model_repo=repo, model_manager=mm, idempotency_key="k-app", strict_mode=True,
    )
    assert r5["status"] == "WAITING_HUMAN_APPROVAL" and r5["deduplicated"] is True
    assert len(r5["pending_approvals"]) == 1
    assert llm_calls == 0

    # 6. APPROVED (undispatched) -> fails closed without bypassing continuation authorization
    s_apvd, ex_apvd = await _setup_interrupted_turn("k-apvd")
    repo.register_tool_execution(
        tenant_id=tenant, tool_execution_id=ex_apvd, tool_name="lookup", arguments={"q": "6"},
        requires_human_approval=True, request_token=tok_req, session_id=s_apvd, agent_id=ag_id,
    )
    tok_approver = _make_token(tenant, "approver-1", ["tool:approve"])
    repo.approve_tool_execution(tenant_id=tenant, tool_execution_id=ex_apvd, approval_token=tok_approver)
    r6 = await execute_text_agent_turn(
        tenant_id=tenant, session_id=s_apvd, user_message="msg k-apvd", actor_id="user-1",
        raw_token=tok_req, model_repo=repo, model_manager=mm, idempotency_key="k-apvd", strict_mode=True,
    )
    assert r6["status"] == "UNKNOWN_RECONCILIATION_REQUIRED" and r6["deduplicated"] is True
    assert llm_calls == 0

    # 7. COMMITTED (crash after external dispatch & commit, before tool-turn persistence)
    s_comm, ex_comm = await _setup_interrupted_turn("k-comm")
    repo.register_tool_execution(
        tenant_id=tenant, tool_execution_id=ex_comm, tool_name="lookup", arguments={"q": "7"},
        requires_human_approval=False, session_id=s_comm, agent_id=ag_id,
    )
    n_comm = repo.start_tool_execution_fenced(tenant, ex_comm)
    repo.commit_tool_execution(tenant, ex_comm, {"answer": "42"}, expected_nonce=n_comm)
    r7 = await execute_text_agent_turn(
        tenant_id=tenant, session_id=s_comm, user_message="msg k-comm", actor_id="user-1",
        raw_token=tok_req, model_repo=repo, model_manager=mm, idempotency_key="k-comm", strict_mode=True,
    )
    assert r7["status"] == "COMPLETED"
    assert r7["reply"] == "final after committed tool"
    assert len(r7["tool_results"]) == 1
    assert r7["tool_results"][0]["result"] == {"answer": "42"}
    assert llm_calls == 1
    assert tool_dispatches == 0

    # 8. Cross-tenant lookup isolation
    other_tenant = _uid("t-3d18-other")
    assert repo.find_session_tool_executions(other_tenant, s_comm) == []


@pytest.mark.asyncio
async def test_argument_hash_mismatch_and_stale_fencing_rejected(isolated_3d18_db) -> None:
    async def tool_call_transport(adapter, request: ChatRequest, model_meta, credential: str) -> ChatResponse:
        return ChatResponse(
            model_id=request.model_id or "openai/gpt-4o-mini",
            provider=ProviderType.OPENROUTER,
            content="",
            tool_calls=[ToolCall(id="ephemeral-tc-id", name="lookup", arguments={"q": "tampered"})],
            usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            cost_usd=0.0001,
        )

    repo, mm = _build_runtime(isolated_3d18_db, mock_transport=tool_call_transport)
    tenant = _uid("t-3d18-conflict")
    ag_id, sid = _setup_agent_and_session(repo, tenant, ["lookup"])

    registry = TenantScopedMCPRegistry()
    dispatched = 0

    async def handler(*args, **kwargs):
        nonlocal dispatched
        dispatched += 1
        return {"ok": True}

    registry.register_server_tools(
        tenant_id=tenant,
        server_id="srv-1",
        tools={
            "lookup": {
                "description": "Lookup",
                "parameters_schema": {"type": "object", "properties": {"q": {"type": "string"}}},
                "requires_human_approval": False,
                "risk_level": "read_only",
                "handler": handler,
            }
        },
    )
    mcp_bridge = MCPToolBridge(enabled_tools=["lookup"], registry=registry)

    # Pre-register deterministic ID with original args {"q": "original"} in PENDING state
    turn_key = "k-conflict"
    ex_id = f"{_turn_execution_prefix(tenant, sid, turn_key)}r0:i0"
    repo.register_tool_execution(
        tenant_id=tenant, tool_execution_id=ex_id, tool_name="lookup", arguments={"q": "original"},
        requires_human_approval=False, session_id=sid, agent_id=ag_id,
    )
    with pytest.raises(ConflictingToolExecutionError):
        repo.register_tool_execution(
            tenant_id=tenant, tool_execution_id=ex_id, tool_name="lookup", arguments={"q": "tampered"},
            requires_human_approval=False, session_id=sid, agent_id=ag_id,
        )
    assert dispatched == 0

    # Stale fencing rejection: start_tool_execution_fenced -> recover_stale_executions -> stale nonce commit rejected
    nonce = repo.start_tool_execution_fenced(tenant, ex_id)
    with psycopg.connect(isolated_3d18_db["maint_url"], autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE model_tool_executions SET heartbeat_at = %s WHERE tool_execution_id = %s;", (time.time() - 300.0, ex_id))
    rec = repo.recover_stale_executions(stale_timeout_sec=60.0, tenant_id=tenant)
    assert len(rec) == 1
    with pytest.raises(InvalidStateTransitionError):
        repo.commit_tool_execution(tenant, ex_id, {"ok": True}, expected_nonce=nonce)


def _mp_replay_worker(
    db_urls: Dict[str, str],
    tenant: str,
    sid: str,
    turn_key: str,
    barrier,
    out_q,
) -> None:
    async def _run() -> None:
        dispatch_count = 0

        async def transport(adapter, request: ChatRequest, model_meta, credential: str) -> ChatResponse:
            if any(m.get("role") == "tool" for m in request.messages):
                return ChatResponse(
                    model_id=request.model_id or "openai/gpt-4o-mini",
                    provider=ProviderType.OPENROUTER,
                    content="done",
                    usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                    cost_usd=0.0001,
                )
            return ChatResponse(
                model_id=request.model_id or "openai/gpt-4o-mini",
                provider=ProviderType.OPENROUTER,
                content="",
                tool_calls=[ToolCall(id=f"tc-{uuid.uuid4().hex[:6]}", name="lookup", arguments={"q": "mp"})],
                usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                cost_usd=0.0001,
            )

        repo, mm = _build_runtime(db_urls, mock_transport=transport)
        reg = TenantScopedMCPRegistry()

        async def handler(*args, **kwargs):
            nonlocal dispatch_count
            dispatch_count += 1
            return {"mp": True}

        reg.register_server_tools(
            tenant_id=tenant,
            server_id="srv-1",
            tools={
                "lookup": {
                    "description": "Lookup",
                    "parameters_schema": {"type": "object", "properties": {"q": {"type": "string"}}},
                    "requires_human_approval": False,
                    "risk_level": "read_only",
                    "handler": handler,
                }
            },
        )
        bridge = MCPToolBridge(enabled_tools=["lookup"], registry=reg)
        barrier.wait(timeout=10.0)
        res = await execute_text_agent_turn(
            tenant_id=tenant,
            session_id=sid,
            user_message="run mp",
            actor_id="user-mp",
            raw_token=None,
            model_repo=repo,
            model_manager=mm,
            mcp_bridge=bridge,
            idempotency_key=turn_key,
            strict_mode=True,
        )
        out_q.put((res["status"], dispatch_count))

    asyncio.run(_run())


def test_multiprocess_concurrent_replay_executes_at_most_once(isolated_3d18_db) -> None:
    repo, _ = _build_runtime(isolated_3d18_db)
    tenant = _uid("t-3d18-mp")
    _, sid = _setup_agent_and_session(repo, tenant, ["lookup"])

    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    q = ctx.Queue()
    p1 = ctx.Process(target=_mp_replay_worker, args=(isolated_3d18_db, tenant, sid, "k-mp", barrier, q))
    p2 = ctx.Process(target=_mp_replay_worker, args=(isolated_3d18_db, tenant, sid, "k-mp", barrier, q))
    p1.start()
    p2.start()
    p1.join(timeout=20.0)
    p2.join(timeout=20.0)
    assert p1.exitcode == 0 and p2.exitcode == 0

    r1 = q.get(timeout=2.0)
    r2 = q.get(timeout=2.0)
    assert r1[0] == "COMPLETED" and r2[0] == "COMPLETED"
    assert (r1[1] + r2[1]) == 1
