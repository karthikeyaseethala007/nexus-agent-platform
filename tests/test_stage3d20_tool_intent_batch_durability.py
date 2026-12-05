"""
Stage 3D.20: Text-Agent Tool Intent Durability & Duplicate-Action Prevention Tests (Offline).

Runs against isolated PostgreSQL `nexus_step2e_test` (never touches `nexus_telephony`).
Covers all 14 required crash-injection, batch-atomicity, regenerated-ID,
conflict-rejection, multiprocess, fencing, and tenant-isolation scenarios.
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
    PostgresModelRepository,
    SessionOwnershipError,
)
from src.core.pricing_catalogue import PricingCatalogue
from src.core.schema_migrations import apply_schema_migrations
from src.core.text_agent import TextAgentError, execute_text_agent_turn
from src.tools.mcp_bridge import MCPToolBridge, TenantScopedMCPRegistry

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"

SIGNING_KEY = "stage3d20-test-signing-key-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d20_db():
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
    ag_id = _uid("ag-3d20")
    sid = _uid("sess-3d20")
    repo.store_tenant_credential(tenant, "openrouter", "sk-or-secret-3d20")
    repo.create_agent(
        tenant,
        {
            "agent_id": ag_id,
            "name": "Batch Durability Agent",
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
async def test_batch_persisted_before_first_dispatch_and_crash_boundaries(isolated_3d20_db) -> None:
    dispatches: List[str] = []
    llm_calls = 0

    class _CrashPoint(RuntimeError):
        pass

    async def transport(adapter, request: ChatRequest, model_meta, credential: str) -> ChatResponse:
        nonlocal llm_calls
        llm_calls += 1
        if any(m.get("role") == "tool" for m in request.messages):
            return ChatResponse(
                model_id=request.model_id or "openai/gpt-4o-mini",
                provider=ProviderType.OPENROUTER,
                content="batch completed",
                usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                cost_usd=0.0001,
            )
        return ChatResponse(
            model_id=request.model_id or "openai/gpt-4o-mini",
            provider=ProviderType.OPENROUTER,
            content="",
            tool_calls=[
                ToolCall(id=_uid("tc-b1"), name="t_one", arguments={"x": 1}),
                ToolCall(id=_uid("tc-b2"), name="t_two", arguments={"x": 2}),
            ],
            usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            cost_usd=0.0001,
        )

    repo, mm = _build_runtime(isolated_3d20_db, mock_transport=transport)
    tenant = _uid("t-3d20-batch")
    ag_id, sid = _setup_agent_and_session(repo, tenant, ["t_one", "t_two"])

    reg = TenantScopedMCPRegistry()
    crash_on_tool_1 = True

    async def h1(**kwargs):
        # Verify BOTH t_one and t_two were already durably registered before t_one dispatches
        execs = repo.find_session_tool_executions(tenant, sid)
        assert [e["tool_name"] for e in execs] == ["t_one", "t_two"]
        if crash_on_tool_1:
            raise _CrashPoint("simulated crash before tool 1 dispatch")
        dispatches.append("t_one")
        return {"res": 1}

    async def h2(**kwargs):
        dispatches.append("t_two")
        return {"res": 2}

    for tname, fn in [("t_one", h1), ("t_two", h2)]:
        reg.register_server_tools(
            tenant_id=tenant,
            server_id="srv-1",
            tools={
                tname: {
                    "description": tname,
                    "parameters_schema": {"type": "object", "properties": {"x": {"type": "integer"}}},
                    "requires_human_approval": False,
                    "risk_level": "read_only",
                    "handler": fn,
                }
            },
        )
    bridge = MCPToolBridge(enabled_tools=["t_one", "t_two"], registry=reg)

    # Simulate crash during tool 1 (after batch + both PENDING rows were durably persisted)
    # Note: MCPToolBridge catches handler exceptions, so raise directly from execute_authorized_tool_call
    orig_exec = mm.execute_authorized_tool_call

    async def crash_before_t1(**kwargs):
        execs = repo.find_session_tool_executions(tenant, sid)
        assert [e["tool_name"] for e in execs] == ["t_one", "t_two"]
        raise BaseException("hard process crash before t1")

    mm.execute_authorized_tool_call = crash_before_t1  # type: ignore[method-assign]
    with pytest.raises(BaseException, match="hard process crash"):
        await execute_text_agent_turn(
            tenant_id=tenant, session_id=sid, user_message="go", actor_id="u1",
            raw_token=None, model_repo=repo, model_manager=mm, mcp_bridge=bridge,
            idempotency_key="k-batch-1", strict_mode=True,
        )
    mm.execute_authorized_tool_call = orig_exec  # type: ignore[method-assign]
    assert dispatches == []

    # Replay after crash before tool 1 -> uses durable batch (never re-invokes LLM), fails closed as unresolved
    llm_before = llm_calls
    r_replay = await execute_text_agent_turn(
        tenant_id=tenant, session_id=sid, user_message="go", actor_id="u1",
        raw_token=None, model_repo=repo, model_manager=mm, mcp_bridge=bridge,
        idempotency_key="k-batch-1", strict_mode=True,
    )
    assert r_replay["status"] == "UNKNOWN_RECONCILIATION_REQUIRED"
    assert llm_calls == llm_before

    # Now test crash after tool 1 commits & before tool 2 commits -> replay reconstructs t1, does not redispatch t1
    _, sid2 = _setup_agent_and_session(repo, tenant, ["t_one", "t_two"])
    crash_on_tool_1 = False
    tc1_id = _uid("tc1")
    tc2_id = _uid("tc2")
    repo.append_voice_turn(
        tenant_id=tenant, agent_id=ag_id, session_id=sid2,
        idempotency_key="k-batch-2:user", role="user", content="go2",
    )
    repo.register_text_tool_intent_batch(
        tenant_id=tenant, agent_id=ag_id, session_id=sid2,
        turn_key="k-batch-2", round_idx=0,
        intents=[
            {"tool_execution_id": tc1_id, "tool_call_id": tc1_id, "tool_name": "t_one", "arguments": {"x": 1}},
            {"tool_execution_id": tc2_id, "tool_call_id": tc2_id, "tool_name": "t_two", "arguments": {"x": 2}},
        ],
    )
    n1 = repo.start_tool_execution_fenced(tenant, tc1_id)
    repo.commit_tool_execution(tenant, tc1_id, {"res": 1}, expected_nonce=n1)
    # tc2_id remains PENDING (crashed before tc2 dispatch) -> replay halts without re-invoking LLM or tc1
    llm_before = llm_calls
    r_mid = await execute_text_agent_turn(
        tenant_id=tenant, session_id=sid2, user_message="go2", actor_id="u1",
        raw_token=None, model_repo=repo, model_manager=mm, mcp_bridge=bridge,
        idempotency_key="k-batch-2", strict_mode=True,
    )
    assert r_mid["status"] == "UNKNOWN_RECONCILIATION_REQUIRED"
    assert [r["tool_execution_id"] for r in r_mid["tool_results"]] == [tc1_id, tc2_id]
    assert llm_calls == llm_before

    # Now commit tc2_id -> crash before tool-turn persistence -> replay reconstructs [tc1, tc2] & finishes
    n2 = repo.start_tool_execution_fenced(tenant, tc2_id)
    repo.commit_tool_execution(tenant, tc2_id, {"res": 2}, expected_nonce=n2)
    r_done = await execute_text_agent_turn(
        tenant_id=tenant, session_id=sid2, user_message="go2", actor_id="u1",
        raw_token=None, model_repo=repo, model_manager=mm, mcp_bridge=bridge,
        idempotency_key="k-batch-2", strict_mode=True,
    )
    assert r_done["status"] == "COMPLETED"
    assert r_done["reply"] == "batch completed"
    assert [r["tool_execution_id"] for r in r_done["tool_results"]] == [tc1_id, tc2_id]
    assert dispatches == []


def test_regenerated_ids_conflicts_fencing_and_tenant_isolation(isolated_3d20_db) -> None:
    repo, _ = _build_runtime(isolated_3d20_db)
    tenant = _uid("t-3d20-reg")
    other_tenant = _uid("t-3d20-other")
    ag_id, sid = _setup_agent_and_session(repo, tenant, ["t_one", "t_two"])

    tc1_orig = _uid("tc-orig-1")
    tc2_orig = _uid("tc-orig-2")
    b1 = repo.register_text_tool_intent_batch(
        tenant_id=tenant, agent_id=ag_id, session_id=sid,
        turn_key="k-regen", round_idx=0,
        intents=[
            {"tool_execution_id": tc1_orig, "tool_call_id": tc1_orig, "tool_name": "t_one", "arguments": {"x": 1}},
            {"tool_execution_id": tc2_orig, "tool_call_id": tc2_orig, "tool_name": "t_two", "arguments": {"x": 2}},
        ],
    )
    assert b1["deduplicated"] is False

    # Regenerated model output with DIFFERENT tool_call IDs but same logical intents -> returns ORIGINAL IDs
    b2 = repo.register_text_tool_intent_batch(
        tenant_id=tenant, agent_id=ag_id, session_id=sid,
        turn_key="k-regen", round_idx=0,
        intents=[
            {"tool_execution_id": _uid("tc-regen-1"), "tool_call_id": "regen-1", "tool_name": "t_one", "arguments": {"x": 1}},
            {"tool_execution_id": _uid("tc-regen-2"), "tool_call_id": "regen-2", "tool_name": "t_two", "arguments": {"x": 2}},
        ],
    )
    assert b2["deduplicated"] is True
    assert [i["tool_execution_id"] for i in b2["payload"]["intents"]] == [tc1_orig, tc2_orig]

    # Regenerated intent with conflicting arguments -> rejected
    with pytest.raises(ConflictingToolExecutionError):
        repo.register_text_tool_intent_batch(
            tenant_id=tenant, agent_id=ag_id, session_id=sid,
            turn_key="k-regen", round_idx=0,
            intents=[
                {"tool_execution_id": tc1_orig, "tool_call_id": tc1_orig, "tool_name": "t_one", "arguments": {"x": 999}},
                {"tool_execution_id": tc2_orig, "tool_call_id": tc2_orig, "tool_name": "t_two", "arguments": {"x": 2}},
            ],
        )

    # Cross-tenant isolation: other tenant cannot see batch executions
    assert repo.find_session_tool_executions(other_tenant, sid) == []
    assert repo.get_tool_execution_record(other_tenant, tc1_orig) is None

    # Stale worker fencing: reconcile_stale_workers_and_sessions bumps generation and blocks old worker
    wk = _uid("wk-3d20")
    repo.register_worker(
        worker_id=wk, tenant_id=tenant, runtime_instance_id="inst-3d20",
        capabilities=["text"], max_capacity=5, heartbeat_ttl_sec=60.0,
    )
    sid_f = _uid("sess-3d20-f")
    own = repo.reserve_agent_session(
        session_id=sid_f, tenant_id=tenant, agent_id=ag_id, worker_id=wk, lease_ttl_sec=60.0,
    )
    with repo.tenant_context(tenant) as cur:
        cur.execute("UPDATE runtime_workers SET lease_expires_at = %s WHERE worker_id = %s;", (time.time() - 30.0, wk))
    repo.reconcile_stale_workers_and_sessions(tenant_id=tenant, worker_grace_sec=0.0)
    with pytest.raises(SessionOwnershipError):
        repo.renew_agent_session_lease(
            session_id=sid_f, tenant_id=tenant, agent_id=ag_id,
            worker_id=wk, expected_generation=int(own["fencing_generation"]),
        )


def _mp_batch_worker(db_urls: Dict[str, str], tenant: str, sid: str, turn_key: str, barrier, out_q) -> None:
    async def _run() -> None:
        dispatches = 0

        async def transport(adapter, request: ChatRequest, model_meta, credential: str) -> ChatResponse:
            if any(m.get("role") == "tool" for m in request.messages):
                return ChatResponse(
                    model_id=request.model_id or "openai/gpt-4o-mini",
                    provider=ProviderType.OPENROUTER,
                    content="mp batch done",
                    usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                    cost_usd=0.0001,
                )
            return ChatResponse(
                model_id=request.model_id or "openai/gpt-4o-mini",
                provider=ProviderType.OPENROUTER,
                content="",
                tool_calls=[
                    ToolCall(id=f"mp-tc1-{uuid.uuid4().hex[:6]}", name="t_one", arguments={"x": 1}),
                    ToolCall(id=f"mp-tc2-{uuid.uuid4().hex[:6]}", name="t_two", arguments={"x": 2}),
                ],
                usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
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
                tn: {
                    "description": tn,
                    "parameters_schema": {"type": "object", "properties": {"x": {"type": "integer"}}},
                    "requires_human_approval": False,
                    "risk_level": "read_only",
                    "handler": handler,
                }
                for tn in ("t_one", "t_two")
            },
        )
        bridge = MCPToolBridge(enabled_tools=["t_one", "t_two"], registry=reg)
        barrier.wait(timeout=10.0)
        res = await execute_text_agent_turn(
            tenant_id=tenant, session_id=sid, user_message="run mp batch", actor_id="u-mp",
            raw_token=None, model_repo=repo, model_manager=mm, mcp_bridge=bridge,
            idempotency_key=turn_key, strict_mode=True,
        )
        out_q.put((res["status"], dispatches, len(res["tool_results"])))

    asyncio.run(_run())


def test_multiprocess_batch_replay_dispatches_each_tool_once(isolated_3d20_db) -> None:
    repo, _ = _build_runtime(isolated_3d20_db)
    tenant = _uid("t-3d20-mp")
    _, sid = _setup_agent_and_session(repo, tenant, ["t_one", "t_two"])

    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    q = ctx.Queue()
    p1 = ctx.Process(target=_mp_batch_worker, args=(isolated_3d20_db, tenant, sid, "k-mp-batch", barrier, q))
    p2 = ctx.Process(target=_mp_batch_worker, args=(isolated_3d20_db, tenant, sid, "k-mp-batch", barrier, q))
    p1.start()
    p2.start()
    p1.join(timeout=20.0)
    p2.join(timeout=20.0)
    assert p1.exitcode == 0 and p2.exitcode == 0

    r1 = q.get(timeout=2.0)
    r2 = q.get(timeout=2.0)
    assert r1[0] == "COMPLETED" and r2[0] == "COMPLETED"
    assert (r1[1] + r2[1]) == 2  # t_one + t_two each dispatched once across both processes
    assert r1[2] == 2 and r2[2] == 2
