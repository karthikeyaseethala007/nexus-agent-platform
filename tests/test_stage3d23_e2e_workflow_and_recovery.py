"""
Stage 3D.23: Text-Agent End-to-End Workflow Verification and Recovery Testing (Offline).

Runs against isolated PostgreSQL `nexus_step2e_test` (never touches `nexus_telephony`).
Exercises the complete text-agent lifecycle through FastAPI endpoints, orchestrator,
durable batch persistence, approval continuation, crash recovery, and multiprocess locking.
Note: Real-browser testing (Stage 3D.15) remains BLOCKED pending owner runtime config.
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
from fastapi.testclient import TestClient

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
from src.core.model_persistence import PostgresModelRepository
from src.core.pricing_catalogue import PricingCatalogue
from src.core.schema_migrations import apply_schema_migrations
from src.core.text_agent import execute_text_agent_turn
from src.tools.mcp_bridge import MCPToolBridge, TenantScopedMCPRegistry
from src.web.server import ControlPlaneDependencies, create_control_plane_app

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"

SIGNING_KEY = "stage3d23-test-signing-key-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d23_db():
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


def _build_e2e_app(db_urls: Dict[str, str]):
    state: Dict[str, Any] = {
        "mode": "chat",
        "llm_calls": 0,
        "dispatches": [],
        "tool_mode": "ok",
    }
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

    async def transport(adapter, request: ChatRequest, model_meta, credential: str) -> ChatResponse:
        state["llm_calls"] += 1
        user_indices = [i for i, m in enumerate(request.messages) if m.get("role") == "user"]
        last_user_idx = user_indices[-1] if user_indices else -1
        if any(m.get("role") == "tool" for m in request.messages[last_user_idx + 1:]):
            return ChatResponse(
                model_id=request.model_id or "openai/gpt-4o-mini",
                provider=ProviderType.OPENROUTER,
                content="assistant after tool",
                usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                cost_usd=0.0001,
            )
        m = state["mode"]
        if m == "low_tool":
            return ChatResponse(
                model_id=request.model_id or "openai/gpt-4o-mini",
                provider=ProviderType.OPENROUTER,
                content="",
                tool_calls=[ToolCall(id=_uid("tc-low"), name="t_low", arguments={"q": "x"})],
                usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                cost_usd=0.0001,
            )
        if m == "high_tool":
            return ChatResponse(
                model_id=request.model_id or "openai/gpt-4o-mini",
                provider=ProviderType.OPENROUTER,
                content="",
                tool_calls=[ToolCall(id=_uid("tc-high"), name="t_high", arguments={"amount": 50})],
                usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                cost_usd=0.0001,
            )
        if m == "multi_tool":
            return ChatResponse(
                model_id=request.model_id or "openai/gpt-4o-mini",
                provider=ProviderType.OPENROUTER,
                content="",
                tool_calls=[
                    ToolCall(id=_uid("tc-m1"), name="t_low", arguments={"q": "1"}),
                    ToolCall(id=_uid("tc-m2"), name="t_low", arguments={"q": "2"}),
                ],
                usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                cost_usd=0.0001,
            )
        user_last = [x.get("content", "") for x in request.messages if x.get("role") == "user"][-1]
        return ChatResponse(
            model_id=request.model_id or "openai/gpt-4o-mini",
            provider=ProviderType.OPENROUTER,
            content=f"reply:{user_last}",
            usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            cost_usd=0.0001,
        )

    adapter = OpenRouterAdapter()
    adapter.mock_network_transport = transport
    mm.register_adapter(ProviderType.OPENROUTER, adapter)

    reg = TenantScopedMCPRegistry()
    bridge = MCPToolBridge(enabled_tools=["t_low", "t_high"], registry=reg)
    app = create_control_plane_app(
        ControlPlaneDependencies(
            authenticator=auth,
            model_repo=repo,
            model_manager=mm,
            mcp_bridge=bridge,
            strict_mode=True,
        )
    )
    return TestClient(app), repo, mm, reg, bridge, state


def test_e2e_normal_low_risk_approval_continuation_and_isolation(isolated_3d23_db) -> None:
    client, repo, _, reg, _, state = _build_e2e_app(isolated_3d23_db)
    tenant_a = _uid("t-3d23-a")
    tenant_b = _uid("t-3d23-b")
    ag_a = _uid("ag-3d23")
    repo.store_tenant_credential(tenant_a, "openrouter", "sk-or-3d23-a")

    async def h_low(**kwargs):
        if state["tool_mode"] == "timeout":
            await asyncio.sleep(5.0)
        state["dispatches"].append(("t_low", kwargs))
        return {"low": True}

    async def h_high(**kwargs):
        state["dispatches"].append(("t_high", kwargs))
        return {"high": True}

    reg.register_server_tools(
        tenant_id=tenant_a,
        server_id="srv-1",
        tools={
            "t_low": {
                "description": "Low",
                "parameters_schema": {"type": "object", "properties": {"q": {"type": "string"}}},
                "requires_human_approval": False,
                "risk_level": "read_only",
                "handler": h_low,
            },
            "t_high": {
                "description": "High",
                "parameters_schema": {"type": "object", "properties": {"amount": {"type": "integer"}}},
                "requires_human_approval": True,
                "risk_level": "destructive_financial",
                "requires_out_of_band_auth": True,
                "handler": h_high,
            },
        },
    )

    hdr_user = {"Authorization": f"Bearer {_make_token(tenant_a, 'user-1', ['agent:read', 'agent:write', 'tool:request', 'tool:execute'])}"}
    hdr_app = {"Authorization": f"Bearer {_make_token(tenant_a, 'approver-1', ['tool:approve', 'tool:read'])}"}
    hdr_exec = {"Authorization": f"Bearer {_make_token(tenant_a, 'exec-1', ['agent:read', 'tool:execute'])}"}
    hdr_b = {"Authorization": f"Bearer {_make_token(tenant_b, 'user-b', ['agent:read', 'agent:write', 'tool:execute'])}"}

    # A. Normal conversation: create agent -> create session -> multi-turn -> history -> tenant isolation
    r_ag = client.post(
        "/api/v1/agents",
        headers=hdr_user,
        json={
            "agent_id": ag_a,
            "name": "E2E Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Helpful.",
            "create_only": True,
            "voice_config": {"enabled_tools": ["t_low", "t_high"]},
        },
    )
    assert r_ag.status_code == 200

    sid = client.post("/api/v1/text/sessions", headers=hdr_user, json={"agent_id": ag_a}).json()["session"]["session_id"]
    assert client.post(f"/api/v1/text/sessions/{sid}/messages", headers=hdr_user, json={"message": "hi 1"}).json()["reply"] == "reply:hi 1"
    assert client.post(f"/api/v1/text/sessions/{sid}/messages", headers=hdr_user, json={"message": "hi 2"}).json()["reply"] == "reply:hi 2"

    hist = client.get(f"/api/v1/text/sessions/{sid}/history", headers=hdr_user).json()
    assert [t["role"] for t in hist["turns"]] == ["user", "assistant", "user", "assistant"]
    assert client.get(f"/api/v1/text/sessions/{sid}/history", headers=hdr_b).status_code == 404

    # B. Low-risk tool execution + replay (no duplicate dispatch)
    state["mode"] = "low_tool"
    r_low = client.post(
        f"/api/v1/text/sessions/{sid}/messages",
        headers=hdr_user,
        json={"message": "run low", "idempotency_key": "k-low"},
    )
    assert r_low.status_code == 200 and r_low.json()["status"] == "COMPLETED"
    assert r_low.json()["reply"] == "assistant after tool"
    assert len(state["dispatches"]) == 1

    r_low_dup = client.post(
        f"/api/v1/text/sessions/{sid}/messages",
        headers=hdr_user,
        json={"message": "run low", "idempotency_key": "k-low"},
    )
    assert r_low_dup.status_code == 200 and r_low_dup.json()["deduplicated"] is True
    assert len(state["dispatches"]) == 1

    # C. Human approval -> approve -> /batches/continue -> COMPLETED + replay
    state["mode"] = "high_tool"
    r_hi = client.post(
        f"/api/v1/text/sessions/{sid}/messages",
        headers=hdr_user,
        json={"message": "run high", "idempotency_key": "k-high"},
    )
    assert r_hi.status_code == 200 and r_hi.json()["status"] == "WAITING_HUMAN_APPROVAL"
    assert len(state["dispatches"]) == 1  # not dispatched yet!
    tc_hi_id = r_hi.json()["pending_approvals"][0]["tool_execution_id"]

    # History shows WAITING_HUMAN_APPROVAL, can_continue=False before approval
    h_pre = client.get(f"/api/v1/text/sessions/{sid}/history", headers=hdr_user).json()
    b_hi = [b for b in h_pre["batches"] if b["turn_key"] == "k-high"][0]
    assert b_hi["batch_status"] == "WAITING_HUMAN_APPROVAL" and b_hi["can_continue"] is False

    # Approve by distinct principal
    r_app = client.post(
        f"/api/v1/tools/{tc_hi_id}/approve",
        headers=hdr_app,
        json={"expected_tool_name": "t_high"},
    )
    assert r_app.status_code == 200

    # History now shows CONTINUABLE, can_continue=True
    h_post = client.get(f"/api/v1/text/sessions/{sid}/history", headers=hdr_user).json()
    b_hi2 = [b for b in h_post["batches"] if b["turn_key"] == "k-high"][0]
    assert b_hi2["batch_status"] == "CONTINUABLE" and b_hi2["can_continue"] is True

    # Continue through Stage 3D.22 API
    r_cont = client.post(
        f"/api/v1/text/sessions/{sid}/batches/continue",
        headers=hdr_exec,
        json={"turn_key": "k-high", "round_idx": 0},
    )
    assert r_cont.status_code == 200 and r_cont.json()["status"] == "COMPLETED"
    assert r_cont.json()["reply"] == "assistant after tool"
    assert len(state["dispatches"]) == 2  # t_high dispatched once!

    # Replay continuation after HTTP response drop -> COMPLETED, no redispatch
    r_cont_dup = client.post(
        f"/api/v1/text/sessions/{sid}/batches/continue",
        headers=hdr_exec,
        json={"turn_key": "k-high", "round_idx": 0},
    )
    assert r_cont_dup.status_code == 200 and r_cont_dup.json()["status"] == "COMPLETED"
    assert len(state["dispatches"]) == 2


def test_e2e_interruption_boundaries_unknown_and_policy_blocks(isolated_3d23_db) -> None:
    client, repo, mm, reg, _, state = _build_e2e_app(isolated_3d23_db)
    tenant = _uid("t-3d23-rec")
    ag = _uid("ag-3d23-rec")
    repo.store_tenant_credential(tenant, "openrouter", "sk-or-3d23-rec")

    async def h_low(**kwargs):
        state["dispatches"].append("t_low")
        return {"ok": True}

    reg.register_server_tools(
        tenant_id=tenant,
        server_id="srv-1",
        tools={
            "t_low": {
                "description": "Low",
                "parameters_schema": {"type": "object", "properties": {"q": {"type": "string"}}},
                "requires_human_approval": False,
                "risk_level": "read_only",
                "handler": h_low,
            }
        },
    )

    hdr = {"Authorization": f"Bearer {_make_token(tenant, 'u-1', ['agent:read', 'agent:write', 'tool:execute'])}"}
    client.post(
        "/api/v1/agents",
        headers=hdr,
        json={
            "agent_id": ag,
            "name": "Recovery E2E",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Helpful.",
            "create_only": True,
            "voice_config": {"enabled_tools": ["t_low"]},
        },
    )
    sid = client.post("/api/v1/text/sessions", headers=hdr, json={"agent_id": ag}).json()["session"]["session_id"]

    # Multi-tool batch interrupted after tool 1 commits, before tool 2 dispatches
    tc1, tc2 = _uid("tc-e1"), _uid("tc-e2")
    repo.append_voice_turn(
        tenant_id=tenant, agent_id=ag, session_id=sid,
        idempotency_key="k-mt:user", role="user", content="multi",
    )
    repo.register_text_tool_intent_batch(
        tenant_id=tenant, agent_id=ag, session_id=sid,
        turn_key="k-mt", round_idx=0,
        intents=[
            {"tool_execution_id": tc1, "tool_call_id": tc1, "tool_name": "t_low", "arguments": {"q": "1"}},
            {"tool_execution_id": tc2, "tool_call_id": tc2, "tool_name": "t_low", "arguments": {"q": "2"}},
        ],
    )
    n1 = repo.start_tool_execution_fenced(tenant, tc1)
    repo.commit_tool_execution(tenant, tc1, {"ok": 1}, expected_nonce=n1)

    # Replay via /messages fails closed without re-invoking LLM or tc1; /batches/continue finishes tc2 once
    llm_before = state["llm_calls"]
    r_msg_replay = client.post(
        f"/api/v1/text/sessions/{sid}/messages",
        headers=hdr,
        json={"message": "multi", "idempotency_key": "k-mt"},
    )
    assert r_msg_replay.status_code == 200
    assert r_msg_replay.json()["status"] == "UNKNOWN_RECONCILIATION_REQUIRED"
    assert state["llm_calls"] == llm_before

    r_cont = client.post(
        f"/api/v1/text/sessions/{sid}/batches/continue",
        headers=hdr,
        json={"turn_key": "k-mt", "round_idx": 0},
    )
    assert r_cont.status_code == 200 and r_cont.json()["status"] == "COMPLETED"
    assert state["dispatches"] == ["t_low"]  # only tc2 dispatched; tc1 reused!

    # UNKNOWN batch never auto-redispatched and /history reports can_continue=False
    tc_u = _uid("tc-u")
    repo.append_voice_turn(
        tenant_id=tenant, agent_id=ag, session_id=sid,
        idempotency_key="k-u:user", role="user", content="unk",
    )
    repo.register_text_tool_intent_batch(
        tenant_id=tenant, agent_id=ag, session_id=sid,
        turn_key="k-u", round_idx=0,
        intents=[{"tool_execution_id": tc_u, "tool_call_id": tc_u, "tool_name": "t_low", "arguments": {"q": "u"}}],
    )
    nu = repo.start_tool_execution_fenced(tenant, tc_u)
    repo.fail_tool_execution(tenant, tc_u, "timeout", is_ambiguous=True, expected_nonce=nu)
    h_u = client.get(f"/api/v1/text/sessions/{sid}/history", headers=hdr).json()
    b_u = [b for b in h_u["batches"] if b["turn_key"] == "k-u"][0]
    assert b_u["batch_status"] == "UNKNOWN_RECONCILIATION_REQUIRED" and b_u["can_continue"] is False
    assert client.post(
        f"/api/v1/text/sessions/{sid}/batches/continue",
        headers=hdr,
        json={"turn_key": "k-u"},
    ).json()["status"] == "UNKNOWN_RECONCILIATION_REQUIRED"

    # NOT_FOUND on unknown batch
    assert client.post(
        f"/api/v1/text/sessions/{sid}/batches/continue",
        headers=hdr,
        json={"turn_key": "nonexistent-batch"},
    ).status_code == 404


def _mp_e2e_worker(db_urls: Dict[str, str], tenant: str, sid: str, turn_key: str, barrier, out_q) -> None:
    async def _run() -> None:
        dispatches = 0
        auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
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

        async def transport(adapter, request: ChatRequest, model_meta, credential: str) -> ChatResponse:
            if any(m.get("role") == "tool" for m in request.messages):
                return ChatResponse(
                    model_id=request.model_id or "openai/gpt-4o-mini",
                    provider=ProviderType.OPENROUTER,
                    content="mp e2e done",
                    usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                    cost_usd=0.0001,
                )
            return ChatResponse(
                model_id=request.model_id or "openai/gpt-4o-mini",
                provider=ProviderType.OPENROUTER,
                content="",
                tool_calls=[ToolCall(id=f"tc-{uuid.uuid4().hex[:6]}", name="t_low", arguments={"q": "mp"})],
                usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                cost_usd=0.0001,
            )

        adapter = OpenRouterAdapter()
        adapter.mock_network_transport = transport
        mm.register_adapter(ProviderType.OPENROUTER, adapter)
        reg = TenantScopedMCPRegistry()

        async def handler(**kwargs):
            nonlocal dispatches
            dispatches += 1
            return {"mp": True}

        reg.register_server_tools(
            tenant_id=tenant,
            server_id="srv-1",
            tools={
                "t_low": {
                    "description": "Low",
                    "parameters_schema": {"type": "object", "properties": {"q": {"type": "string"}}},
                    "requires_human_approval": False,
                    "risk_level": "read_only",
                    "handler": handler,
                }
            },
        )
        bridge = MCPToolBridge(enabled_tools=["t_low"], registry=reg)
        barrier.wait(timeout=10.0)
        res = await execute_text_agent_turn(
            tenant_id=tenant, session_id=sid, user_message="mp", actor_id="u-mp",
            raw_token=None, model_repo=repo, model_manager=mm, mcp_bridge=bridge,
            idempotency_key=turn_key, strict_mode=True,
        )
        out_q.put((res["status"], dispatches))

    asyncio.run(_run())


def test_e2e_multiprocess_same_session_turn_dispatches_once(isolated_3d23_db) -> None:
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = PostgresModelRepository(
        pg_uri=isolated_3d23_db["app_url"],
        maintenance_pg_uri=isolated_3d23_db["maint_url"],
        master_kek=MASTER_KEK_STR.encode("utf-8"),
        authenticator=auth,
        use_pool=False,
    )
    tenant = _uid("t-3d23-mp")
    ag = _uid("ag-3d23-mp")
    sid = _uid("sess-3d23-mp")
    repo.store_tenant_credential(tenant, "openrouter", "sk-or-3d23-mp")
    repo.create_agent(
        tenant,
        {
            "agent_id": ag,
            "name": "MP E2E",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Helpful.",
            "enabled": True,
            "voice_config": {"enabled_tools": ["t_low"]},
        },
        actor_id="admin",
    )
    repo.reserve_agent_session(session_id=sid, tenant_id=tenant, agent_id=ag, worker_id="text-control-plane")

    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    q = ctx.Queue()
    p1 = ctx.Process(target=_mp_e2e_worker, args=(isolated_3d23_db, tenant, sid, "k-mp-e2e", barrier, q))
    p2 = ctx.Process(target=_mp_e2e_worker, args=(isolated_3d23_db, tenant, sid, "k-mp-e2e", barrier, q))
    p1.start()
    p2.start()
    p1.join(timeout=20.0)
    p2.join(timeout=20.0)
    assert p1.exitcode == 0 and p2.exitcode == 0
    r1, r2 = q.get(timeout=2.0), q.get(timeout=2.0)
    assert r1[0] == "COMPLETED" and r2[0] == "COMPLETED"
    assert (r1[1] + r2[1]) == 1
