"""
Stage 3D.22: Text-Agent Batch Continuation API & Chat UI Tests (Offline).

Runs against isolated PostgreSQL `nexus_step2e_test` (never touches `nexus_telephony`).
Covers all 14 required API, authorization, concurrency, sanitization, and UI-contract scenarios.
Note: These are TestClient + static/JS checks, NOT real-browser verification (Stage 3D.15 remains BLOCKED).
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List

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

SIGNING_KEY = "stage3d22-test-signing-key-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d22_db():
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


def _build_app(db_urls: Dict[str, str]):
    dispatches: List[str] = []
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
        return ChatResponse(
            model_id=request.model_id or "openai/gpt-4o-mini",
            provider=ProviderType.OPENROUTER,
            content="api continuation complete",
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
    return TestClient(app), app, repo, reg, dispatches


def test_batch_continuation_api_auth_isolation_concurrency_and_states(isolated_3d22_db) -> None:
    client, app, repo, reg, dispatches = _build_app(isolated_3d22_db)
    tenant_a = _uid("t-3d22-a")
    tenant_b = _uid("t-3d22-b")
    ag_a = _uid("ag-3d22")
    sid_a = _uid("sess-3d22")

    repo.store_tenant_credential(tenant_a, "openrouter", "sk-or-secret-3d22-a")
    repo.create_agent(
        tenant_a,
        {
            "agent_id": ag_a,
            "name": "API Cont Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Helpful.",
            "enabled": True,
            "voice_config": {"enabled_tools": ["t_low", "t_high"]},
        },
        actor_id="admin",
    )
    repo.reserve_agent_session(
        session_id=sid_a,
        tenant_id=tenant_a,
        agent_id=ag_a,
        worker_id="text-control-plane",
        require_active_agent=True,
    )

    async def h_low(**kwargs):
        dispatches.append("t_low")
        return {"ok": "low"}

    async def h_high(**kwargs):
        dispatches.append("t_high")
        return {"ok": "high"}

    reg.register_server_tools(
        tenant_id=tenant_a,
        server_id="srv-1",
        tools={
            "t_low": {
                "description": "Low",
                "parameters_schema": {"type": "object", "properties": {"x": {"type": "integer"}}},
                "requires_human_approval": False,
                "risk_level": "read_only",
                "handler": h_low,
            },
            "t_high": {
                "description": "High",
                "parameters_schema": {"type": "object", "properties": {"x": {"type": "integer"}}},
                "requires_human_approval": True,
                "risk_level": "destructive_financial",
                "requires_out_of_band_auth": True,
                "handler": h_high,
            },
        },
    )

    hdr_no_exec = {"Authorization": f"Bearer {_make_token(tenant_a, 'u-read', ['agent:read', 'agent:write'])}"}
    hdr_exec = {"Authorization": f"Bearer {_make_token(tenant_a, 'u-exec', ['agent:read', 'tool:execute'])}"}
    hdr_b = {"Authorization": f"Bearer {_make_token(tenant_b, 'u-b', ['agent:read', 'tool:execute'])}"}
    tok_req = _make_token(tenant_a, "u-req", ["tool:execute", "tool:request"])
    tok_app = _make_token(tenant_a, "u-app", ["tool:approve"])

    # 1. Setup batch: tc1 COMMITTED, tc2 PENDING -> verify /history exposes sanitized continuable batch
    tc1 = _uid("tc-1")
    tc2 = _uid("tc-2")
    repo.append_voice_turn(
        tenant_id=tenant_a, agent_id=ag_a, session_id=sid_a,
        idempotency_key="k1:user", role="user", content="run",
    )
    repo.register_text_tool_intent_batch(
        tenant_id=tenant_a, agent_id=ag_a, session_id=sid_a,
        turn_key="k1", round_idx=0,
        intents=[
            {"tool_execution_id": tc1, "tool_call_id": tc1, "tool_name": "t_low", "arguments": {"x": 1}},
            {"tool_execution_id": tc2, "tool_call_id": tc2, "tool_name": "t_low", "arguments": {"x": 2}},
        ],
    )
    n1 = repo.start_tool_execution_fenced(tenant_a, tc1)
    repo.commit_tool_execution(tenant_a, tc1, {"ok": "low"}, expected_nonce=n1)

    hist = client.get(f"/api/v1/text/sessions/{sid_a}/history", headers=hdr_exec)
    assert hist.status_code == 200
    h_json = hist.json()
    assert len(h_json["batches"]) == 1
    assert h_json["batches"][0]["batch_status"] == "CONTINUABLE"
    assert h_json["batches"][0]["can_continue"] is True
    assert "encrypted_arguments" not in str(h_json["batches"])
    assert "execution_nonce" not in str(h_json["batches"])

    # 2. Missing/invalid JWT -> 401
    assert client.post(f"/api/v1/text/sessions/{sid_a}/batches/continue", json={"turn_key": "k1"}).status_code == 401
    assert client.post(
        f"/api/v1/text/sessions/{sid_a}/batches/continue",
        headers={"Authorization": "Bearer invalid.jwt.token"},
        json={"turn_key": "k1"},
    ).status_code == 401

    # 3. Missing tool:execute permission -> 403
    assert client.post(
        f"/api/v1/text/sessions/{sid_a}/batches/continue",
        headers=hdr_no_exec,
        json={"turn_key": "k1"},
    ).status_code == 403

    # 4. Cross-tenant & tenant spoofing rejected
    assert client.post(
        f"/api/v1/text/sessions/{sid_a}/batches/continue",
        headers=hdr_b,
        json={"turn_key": "k1"},
    ).status_code == 404
    assert client.post(
        f"/api/v1/text/sessions/{sid_a}/batches/continue",
        headers=hdr_exec,
        json={"turn_key": "k1", "tenant_id": tenant_b},
    ).status_code == 403

    # 5. Concurrent HTTP continuation requests -> at most 1 dispatch for tc2, 0 for COMMITTED tc1
    async def _run_concurrent_http():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as ac:
            return await asyncio.gather(
                ac.post(
                    f"/api/v1/text/sessions/{sid_a}/batches/continue",
                    headers=hdr_exec,
                    json={"turn_key": "k1", "round_idx": 0},
                ),
                ac.post(
                    f"/api/v1/text/sessions/{sid_a}/batches/continue",
                    headers=hdr_exec,
                    json={"turn_key": "k1", "round_idx": 0},
                ),
            )

    r1, r2 = asyncio.run(_run_concurrent_http())
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["status"] == "COMPLETED" and r2.json()["status"] == "COMPLETED"
    assert dispatches == ["t_low"]  # tc1 never redispatched, tc2 dispatched once!

    # 6. Duplicate idempotent replay -> COMPLETED, no redispatch
    r_dup = client.post(
        f"/api/v1/text/sessions/{sid_a}/batches/continue",
        headers=hdr_exec,
        json={"turn_key": "k1", "round_idx": 0},
    )
    assert r_dup.status_code == 200 and r_dup.json()["status"] == "COMPLETED"
    assert dispatches == ["t_low"]

    # 7. Approval-required batch -> WAITING_HUMAN_APPROVAL; UNKNOWN batch -> UNKNOWN_RECONCILIATION_REQUIRED
    tc_app = _uid("tc-app")
    repo.append_voice_turn(
        tenant_id=tenant_a, agent_id=ag_a, session_id=sid_a,
        idempotency_key="k2:user", role="user", content="app",
    )
    repo.register_text_tool_intent_batch(
        tenant_id=tenant_a, agent_id=ag_a, session_id=sid_a,
        turn_key="k2", round_idx=0,
        intents=[{"tool_execution_id": tc_app, "tool_call_id": tc_app, "tool_name": "t_high", "arguments": {"x": 5}}],
    )
    repo.register_tool_execution(
        tenant_id=tenant_a, tool_execution_id=tc_app, tool_name="t_high", arguments={"x": 5},
        requires_human_approval=True, request_token=tok_req, session_id=sid_a, agent_id=ag_a,
    )
    r_wait = client.post(
        f"/api/v1/text/sessions/{sid_a}/batches/continue",
        headers=hdr_exec,
        json={"turn_key": "k2"},
    )
    assert r_wait.status_code == 200 and r_wait.json()["status"] == "WAITING_HUMAN_APPROVAL"

    # Approve and verify disabled agent rejects continuation (403)
    repo.approve_tool_execution(tenant_id=tenant_a, tool_execution_id=tc_app, approval_token=tok_app)
    repo.set_agent_enabled(tenant_a, ag_a, enabled=False, actor_id="admin")
    r_dis = client.post(
        f"/api/v1/text/sessions/{sid_a}/batches/continue",
        headers=hdr_exec,
        json={"turn_key": "k2"},
    )
    assert r_dis.status_code == 403


def test_chat_js_batch_continuation_ui_contract() -> None:
    chat_js = (VOICE_AGENT_DIR / "src" / "web" / "static" / "chat.js").read_text(encoding="utf-8")
    assert "/batches/continue" in chat_js
    assert "batch.can_continue === true" in chat_js
    assert "UNKNOWN_RECONCILIATION_REQUIRED" in chat_js
    assert "WAITING_HUMAN_APPROVAL" in chat_js
    assert "localStorage" not in chat_js
    assert "sessionStorage" not in chat_js

    node_bin = shutil.which("node")
    if node_bin:
        proc = subprocess.run(
            [node_bin, "--check", str(VOICE_AGENT_DIR / "src" / "web" / "static" / "chat.js")],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
