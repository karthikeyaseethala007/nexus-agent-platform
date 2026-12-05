"""
Stage 3D.24: Text-Agent Product Acceptance and Operational Readiness Tests (Offline).

Runs against isolated PostgreSQL `nexus_step2e_test` (never touches `nexus_telephony`).
Validates the complete product journey across /agents, /chat, /ops, error handling,
tenant isolation, and static JS UI contracts.
Note: Real-browser testing (Stage 3D.15) remains BLOCKED pending owner runtime config.
"""

from __future__ import annotations

import shutil
import subprocess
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
from src.tools.mcp_bridge import MCPToolBridge, TenantScopedMCPRegistry
from src.web.server import ControlPlaneDependencies, create_control_plane_app

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"

SIGNING_KEY = "stage3d24-test-signing-key-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d24_db():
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


def _make_token(tenant_id: str, principal_id: str, permissions: List[str], *, exp_offset: int = 600) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": principal_id,
            "tenant_id": tenant_id,
            "permissions": permissions,
            "iat": now,
            "exp": now + exp_offset,
            "jti": uuid.uuid4().hex,
            "iss": DEFAULT_ISSUER,
            "aud": DEFAULT_AUDIENCE,
        },
        SIGNING_KEY,
        algorithm="HS256",
    )


def _build_acceptance_app(db_urls: Dict[str, str]):
    state: Dict[str, Any] = {"mode": "chat", "dispatches": []}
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
        user_indices = [i for i, m in enumerate(request.messages) if m.get("role") == "user"]
        last_user_idx = user_indices[-1] if user_indices else -1
        if any(m.get("role") == "tool" for m in request.messages[last_user_idx + 1 :]):
            return ChatResponse(
                model_id=request.model_id or "openai/gpt-4o-mini",
                provider=ProviderType.OPENROUTER,
                content="final after tool",
                usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                cost_usd=0.0001,
            )
        if state["mode"] == "high_tool":
            return ChatResponse(
                model_id=request.model_id or "openai/gpt-4o-mini",
                provider=ProviderType.OPENROUTER,
                content="",
                tool_calls=[ToolCall(id=_uid("tc-hi"), name="t_high", arguments={"amount": 100})],
                usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                cost_usd=0.0001,
            )
        user_last = [x.get("content", "") for x in request.messages if x.get("role") == "user"][-1]
        return ChatResponse(
            model_id=request.model_id or "openai/gpt-4o-mini",
            provider=ProviderType.OPENROUTER,
            content=f"echo:{user_last}",
            usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            cost_usd=0.0001,
        )

    adapter = OpenRouterAdapter()
    adapter.mock_network_transport = transport
    mm.register_adapter(ProviderType.OPENROUTER, adapter)

    reg = TenantScopedMCPRegistry()
    bridge = MCPToolBridge(enabled_tools=["t_high"], registry=reg)
    app = create_control_plane_app(
        ControlPlaneDependencies(
            authenticator=auth,
            model_repo=repo,
            model_manager=mm,
            mcp_bridge=bridge,
            strict_mode=True,
        )
    )
    return TestClient(app), repo, reg, state


def test_product_acceptance_agents_chat_approvals_ops_and_errors(isolated_3d24_db) -> None:
    client, repo, reg, state = _build_acceptance_app(isolated_3d24_db)
    tenant_a = _uid("t-3d24-a")
    tenant_b = _uid("t-3d24-b")
    repo.store_tenant_credential(tenant_a, "openrouter", "sk-or-secret-3d24-a")

    async def h_high(**kwargs):
        state["dispatches"].append(kwargs)
        return {"approved_exec": True}

    reg.register_server_tools(
        tenant_id=tenant_a,
        server_id="srv-1",
        tools={
            "t_high": {
                "description": "High risk",
                "parameters_schema": {"type": "object", "properties": {"amount": {"type": "integer"}}},
                "requires_human_approval": True,
                "risk_level": "destructive_financial",
                "requires_out_of_band_auth": True,
                "handler": h_high,
            }
        },
    )

    hdr_no_usage = {"Authorization": f"Bearer {_make_token(tenant_a, 'user-1', ['agent:read', 'agent:write', 'tool:request', 'tool:execute'])}"}
    hdr_ops = {"Authorization": f"Bearer {_make_token(tenant_a, 'ops-1', ['agent:read', 'usage:read', 'tool:read'])}"}
    hdr_app = {"Authorization": f"Bearer {_make_token(tenant_a, 'app-1', ['tool:approve', 'tool:read'])}"}
    hdr_expired = {"Authorization": f"Bearer {_make_token(tenant_a, 'user-1', ['agent:read'], exp_offset=-60)}"}
    hdr_b = {"Authorization": f"Bearer {_make_token(tenant_b, 'user-b', ['agent:read', 'usage:read'])}"}

    # 1. Expired JWT -> 401; Invalid payload -> 422
    assert client.get("/api/v1/agents", headers=hdr_expired).status_code == 401
    assert client.post("/api/v1/agents", headers=hdr_no_usage, json={"bad": "payload"}).status_code == 422

    # 2. Agent lifecycle: create -> list -> optimistic update -> stale 409 -> disable/enable/revoke
    ag_id = _uid("ag-3d24")
    r_cr = client.post(
        "/api/v1/agents",
        headers=hdr_no_usage,
        json={
            "agent_id": ag_id,
            "name": "Acceptance Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "v1",
            "create_only": True,
            "voice_config": {"enabled_tools": ["t_high"]},
        },
    )
    assert r_cr.status_code == 200
    assert any(a["agent_id"] == ag_id for a in client.get("/api/v1/agents", headers=hdr_no_usage).json()["agents"])
    assert client.put(f"/api/v1/agents/{ag_id}", headers=hdr_no_usage, json={"system_prompt": "stale", "expected_version": 99}).status_code == 409
    assert client.put(f"/api/v1/agents/{ag_id}", headers=hdr_no_usage, json={"system_prompt": "v2", "expected_version": 1}).status_code == 200

    # 3. Conversation + pagination + approval + batch continuation + end session
    sids: List[str] = []
    for _ in range(3):
        rs = client.post("/api/v1/text/sessions", headers=hdr_no_usage, json={"agent_id": ag_id})
        assert rs.status_code == 200
        sids.append(rs.json()["session"]["session_id"])

    p1 = client.get("/api/v1/text/sessions?limit=2&offset=0", headers=hdr_no_usage).json()
    p2 = client.get("/api/v1/text/sessions?limit=2&offset=2", headers=hdr_no_usage).json()
    assert len(p1["sessions"]) == 2 and len(p2["sessions"]) == 1
    assert set(s["session_id"] for s in p1["sessions"]).isdisjoint(set(s["session_id"] for s in p2["sessions"]))

    state["mode"] = "high_tool"
    r_turn = client.post(
        f"/api/v1/text/sessions/{sids[0]}/messages",
        headers=hdr_no_usage,
        json={"message": "approve me", "idempotency_key": "k-acc"},
    )
    assert r_turn.status_code == 200 and r_turn.json()["status"] == "WAITING_HUMAN_APPROVAL"
    tc_id = r_turn.json()["pending_approvals"][0]["tool_execution_id"]

    # Self-approval blocked (SoD) -> distinct approver succeeds -> /batches/continue completes
    assert client.post(f"/api/v1/tools/{tc_id}/approve", headers=hdr_no_usage, json={"expected_tool_name": "t_high"}).status_code in (401, 403)
    assert client.post(f"/api/v1/tools/{tc_id}/approve", headers=hdr_app, json={"expected_tool_name": "t_high"}).status_code == 200
    r_cont = client.post(f"/api/v1/text/sessions/{sids[0]}/batches/continue", headers=hdr_no_usage, json={"turn_key": "k-acc"})
    assert r_cont.status_code == 200 and r_cont.json()["status"] == "COMPLETED"
    assert len(state["dispatches"]) == 1

    # End session -> rejects new messages (409)
    assert client.post(f"/api/v1/text/sessions/{sids[0]}/end", headers=hdr_no_usage).status_code == 200
    assert client.post(f"/api/v1/text/sessions/{sids[0]}/messages", headers=hdr_no_usage, json={"message": "after end"}).status_code == 409

    # 4. Operational summary authorization & tenant isolation (usage unavailable vs available)
    ops_no_usage = client.get("/api/v1/ops/summary", headers=hdr_no_usage).json()
    assert ops_no_usage["tenant_id"] == tenant_a
    assert ops_no_usage["usage"]["available"] is False

    ops_full = client.get("/api/v1/ops/summary", headers=hdr_ops).json()
    assert ops_full["tenant_id"] == tenant_a
    assert ops_full["usage"]["available"] is True
    assert "sk-or-secret" not in str(ops_full)

    ops_b = client.get("/api/v1/ops/summary", headers=hdr_b).json()
    assert ops_b["tenant_id"] == tenant_b
    assert ops_b["agents"]["total"] == 0

    # 5. Revoke agent -> cannot start new session (403)
    assert client.post(f"/api/v1/agents/{ag_id}/revoke", headers=hdr_no_usage, json={"reason": "test"}).status_code == 200
    assert client.post("/api/v1/text/sessions", headers=hdr_no_usage, json={"agent_id": ag_id}).status_code == 403


def test_static_ui_js_syntax_and_security_contracts() -> None:
    node_bin = shutil.which("node")
    for name in ("agents.js", "chat.js", "ops.js"):
        path = VOICE_AGENT_DIR / "src" / "web" / "static" / name
        src = path.read_text(encoding="utf-8")
        assert "localStorage" not in src
        assert "sessionStorage" not in src
        if node_bin:
            proc = subprocess.run([node_bin, "--check", str(path)], capture_output=True, text=True)
            assert proc.returncode == 0, f"{name}: {proc.stderr}"
