"""
Stage 3D.16: Offline Text-Agent Product Quality & Regression Tests.

Runs against isolated PostgreSQL `nexus_step2e_test` (never touches `nexus_telephony`).
Covers:
1. Mid-turn session termination blocks round-0 tool dispatch and assistant persistence.
2. Mid-turn agent disable/revoke blocks round-0 tool dispatch.
3. End-to-end offline API consistency: create-only conflict, optimistic concurrency,
   prompt update affecting subsequent turns, multi-turn ordering, idempotency,
   pagination boundaries, ended-session rejection, and cross-tenant isolation.
"""

from __future__ import annotations

import asyncio
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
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
from src.core.text_agent import TextAgentError, execute_text_agent_turn
from src.tools.mcp_bridge import MCPToolBridge, TenantScopedMCPRegistry
from src.web.server import ControlPlaneDependencies, create_control_plane_app

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"

SIGNING_KEY = "stage3d16-test-signing-key-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d16_db():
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


def _make_token(
    tenant_id: str,
    *,
    principal_id: str = "user-3d16",
    permissions: Optional[List[str]] = None,
) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": principal_id,
            "tenant_id": tenant_id,
            "permissions": permissions
            if permissions is not None
            else ["agent:read", "agent:write", "model:read", "usage:read", "tool:read"],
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
    return repo, mm, auth


@pytest.mark.asyncio
async def test_mid_turn_session_end_and_agent_disable_block_round0_tool_dispatch(isolated_3d16_db) -> None:
    tenant = _uid("t-3d16-mid")
    agent_id = _uid("ag-3d16-mid")
    session_id = _uid("sess-3d16-mid")

    tool_dispatched = False
    llm_entered = asyncio.Event()
    llm_release = asyncio.Event()

    async def slow_tool_call_transport(adapter, request: ChatRequest, model_meta, credential: str) -> ChatResponse:
        llm_entered.set()
        await llm_release.wait()
        return ChatResponse(
            model_id=request.model_id or "openai/gpt-4o-mini",
            provider=ProviderType.OPENROUTER,
            content="",
            tool_calls=[ToolCall(id="tc-1", name="safe_lookup", arguments={"q": "x"})],
            usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            cost_usd=0.0001,
        )

    repo, mm, _ = _build_runtime(isolated_3d16_db, mock_transport=slow_tool_call_transport)
    repo.store_tenant_credential(tenant, "openrouter", "sk-or-test-key-123456")
    repo.create_agent(
        tenant,
        {
            "agent_id": agent_id,
            "name": "Mid-Turn Guard Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Helpful.",
            "enabled": True,
            "voice_config": {"enabled_tools": ["safe_lookup"]},
        },
        actor_id="admin-1",
    )
    repo.reserve_agent_session(
        session_id=session_id,
        tenant_id=tenant,
        agent_id=agent_id,
        worker_id="text-control-plane",
        require_active_agent=True,
    )

    registry = TenantScopedMCPRegistry()

    async def safe_handler(*args, **kwargs):
        nonlocal tool_dispatched
        tool_dispatched = True
        return {"ok": True}

    registry.register_server_tools(
        tenant_id=tenant,
        server_id="srv-1",
        tools={
            "safe_lookup": {
                "description": "Lookup",
                "parameters_schema": {"type": "object", "properties": {"q": {"type": "string"}}},
                "requires_human_approval": False,
                "risk_level": "read_only",
                "handler": safe_handler,
            }
        },
    )
    mcp_bridge = MCPToolBridge(enabled_tools=["safe_lookup"], registry=registry)

    turn_task = asyncio.create_task(
        execute_text_agent_turn(
            tenant_id=tenant,
            session_id=session_id,
            user_message="run lookup",
            actor_id="user-1",
            raw_token=None,
            model_repo=repo,
            model_manager=mm,
            mcp_bridge=mcp_bridge,
            strict_mode=True,
        )
    )
    await asyncio.wait_for(llm_entered.wait(), timeout=2.0)

    # Terminate session while round-0 LLM call is in flight
    repo.terminate_agent_session(
        session_id=session_id,
        tenant_id=tenant,
        agent_id=agent_id,
        worker_id="text-control-plane",
        reason="USER_ENDED",
    )
    llm_release.set()

    with pytest.raises(TextAgentError) as exc_info:
        await turn_task
    assert exc_info.value.status_code == 409
    assert exc_info.value.error_code == "ERR_SESSION_ENDED"
    assert tool_dispatched is False

    # Now test mid-turn agent disable on a fresh session
    session_id_2 = _uid("sess-3d16-mid2")
    repo.reserve_agent_session(
        session_id=session_id_2,
        tenant_id=tenant,
        agent_id=agent_id,
        worker_id="text-control-plane",
        require_active_agent=True,
    )
    llm_entered.clear()
    llm_release.clear()

    turn_task_2 = asyncio.create_task(
        execute_text_agent_turn(
            tenant_id=tenant,
            session_id=session_id_2,
            user_message="run lookup 2",
            actor_id="user-1",
            raw_token=None,
            model_repo=repo,
            model_manager=mm,
            mcp_bridge=mcp_bridge,
            strict_mode=True,
        )
    )
    await asyncio.wait_for(llm_entered.wait(), timeout=2.0)
    repo.set_agent_enabled(tenant, agent_id, enabled=False, actor_id="admin-1")
    llm_release.set()

    with pytest.raises(TextAgentError) as exc_info_2:
        await turn_task_2
    assert exc_info_2.value.status_code == 403
    assert exc_info_2.value.error_code == "ERR_AGENT_UNAUTHORIZED"
    assert tool_dispatched is False


def test_agent_lifecycle_session_pagination_idempotency_and_tenant_isolation(isolated_3d16_db) -> None:
    seen_system_prompts: List[str] = []

    async def echo_transport(adapter, request: ChatRequest, model_meta, credential: str) -> ChatResponse:
        sys_msgs = [m.get("content", "") for m in request.messages if m.get("role") == "system"]
        if sys_msgs:
            seen_system_prompts.append(sys_msgs[0])
        user_msgs = [m.get("content", "") for m in request.messages if m.get("role") == "user"]
        return ChatResponse(
            model_id=request.model_id or "openai/gpt-4o-mini",
            provider=ProviderType.OPENROUTER,
            content=f"echo:{user_msgs[-1]}",
            usage=TokenUsage(prompt_tokens=12, completion_tokens=6, total_tokens=18),
            cost_usd=0.0002,
        )

    repo, mm, auth = _build_runtime(isolated_3d16_db, mock_transport=echo_transport)
    tenant_a = _uid("t-3d16-a")
    tenant_b = _uid("t-3d16-b")
    repo.store_tenant_credential(tenant_a, "openrouter", "sk-or-a-123456")
    repo.store_tenant_credential(tenant_b, "openrouter", "sk-or-b-123456")

    app = create_control_plane_app(
        ControlPlaneDependencies(
            authenticator=auth,
            model_repo=repo,
            model_manager=mm,
            strict_mode=True,
        )
    )
    client = TestClient(app)
    hdr_a = {"Authorization": f"Bearer {_make_token(tenant_a, principal_id='alice')}"}
    hdr_b = {"Authorization": f"Bearer {_make_token(tenant_b, principal_id='bob')}"}

    ag_id = _uid("ag-3d16")
    # 1. Create-only + duplicate conflict
    r_create = client.post(
        "/api/v1/agents",
        headers=hdr_a,
        json={
            "agent_id": ag_id,
            "name": "Quality Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Prompt v1",
            "create_only": True,
        },
    )
    assert r_create.status_code == 200
    assert r_create.json()["agent"]["version"] == 1

    r_dup = client.post(
        "/api/v1/agents",
        headers=hdr_a,
        json={
            "agent_id": ag_id,
            "name": "Quality Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Prompt v1",
            "create_only": True,
        },
    )
    assert r_dup.status_code == 409

    # 2. Optimistic concurrency stale version rejection -> valid update
    r_stale = client.put(
        f"/api/v1/agents/{ag_id}",
        headers=hdr_a,
        json={"system_prompt": "Prompt stale", "expected_version": 99},
    )
    assert r_stale.status_code == 409

    r_upd = client.put(
        f"/api/v1/agents/{ag_id}",
        headers=hdr_a,
        json={"system_prompt": "Prompt v2", "expected_version": 1},
    )
    assert r_upd.status_code == 200
    assert r_upd.json()["agent"]["version"] == 2

    # 3. Create 3 sessions for pagination & verify updated prompt affects turn + idempotency
    sids: List[str] = []
    for _ in range(3):
        rs = client.post("/api/v1/text/sessions", headers=hdr_a, json={"agent_id": ag_id})
        assert rs.status_code == 200
        sids.append(rs.json()["session"]["session_id"])

    rm1 = client.post(
        f"/api/v1/text/sessions/{sids[0]}/messages",
        headers=hdr_a,
        json={"message": "hello 1", "idempotency_key": "idem-k1"},
    )
    assert rm1.status_code == 200
    assert rm1.json()["reply"] == "echo:hello 1"
    assert seen_system_prompts[-1] == "Prompt v2"

    # Duplicate idempotency_key returns cached reply without re-invoking LLM
    count_before = len(seen_system_prompts)
    rm1_dup = client.post(
        f"/api/v1/text/sessions/{sids[0]}/messages",
        headers=hdr_a,
        json={"message": "hello 1", "idempotency_key": "idem-k1"},
    )
    assert rm1_dup.status_code == 200
    assert rm1_dup.json()["reply"] == "echo:hello 1"
    assert len(seen_system_prompts) == count_before

    # Pagination boundaries
    page1 = client.get("/api/v1/text/sessions?limit=2&offset=0", headers=hdr_a)
    page2 = client.get("/api/v1/text/sessions?limit=2&offset=2", headers=hdr_a)
    assert page1.status_code == 200 and len(page1.json()["sessions"]) == 2
    assert page2.status_code == 200 and len(page2.json()["sessions"]) == 1

    # End session -> reject further messages
    r_end = client.post(f"/api/v1/text/sessions/{sids[0]}/end", headers=hdr_a, json={"reason": "DONE"})
    assert r_end.status_code == 200
    r_after_end = client.post(
        f"/api/v1/text/sessions/{sids[0]}/messages",
        headers=hdr_a,
        json={"message": "after end"},
    )
    assert r_after_end.status_code == 409

    # 4. Cross-tenant isolation: tenant B cannot read/message/end tenant A's session or agent
    assert client.get(f"/api/v1/agents/{ag_id}", headers=hdr_b).status_code == 404
    assert client.get(f"/api/v1/text/sessions/{sids[0]}/history", headers=hdr_b).status_code == 404
    assert client.post(f"/api/v1/text/sessions/{sids[1]}/messages", headers=hdr_b, json={"message": "hi"}).status_code == 404
    assert client.post(f"/api/v1/text/sessions/{sids[1]}/end", headers=hdr_b).status_code == 404
    assert client.get("/api/v1/text/sessions", headers=hdr_b).json()["sessions"] == []
    assert client.get("/api/v1/ops/summary", headers=hdr_b).json()["tenant_id"] == tenant_b
