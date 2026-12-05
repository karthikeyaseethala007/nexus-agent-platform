"""
Stage 3D.11: Text Platform Integration & Product Readiness Tests (Offline)
Runs against isolated PostgreSQL `nexus_step2e_test` (never touches `nexus_telephony`).
"""

from __future__ import annotations

import json
import os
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
from src.core.model_manager import ExecutionMode, ModelManager, ProviderType
from src.core.model_persistence import PostgresModelRepository
from src.core.pricing_catalogue import PricingCatalogue
from src.core.schema_migrations import apply_schema_migrations
from src.tools.n8n_bridge import N8NWorkflowBridge
from src.web.server import ControlPlaneDependencies, create_control_plane_app

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"

SIGNING_KEY = "stage3d11-test-signing-key-at-least-32-bytes!"
N8N_SECRET = "stage3d11-n8n-webhook-secret-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d11_db():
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


def _make_token(tenant_id: str, *, principal_id: str, permissions: Optional[List[str]] = None) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": principal_id,
            "tenant_id": tenant_id,
            "permissions": permissions
            if permissions is not None
            else [
                "agent:read",
                "agent:write",
                "model:read",
                "tool:read",
                "tool:execute",
                "tool:approve",
                "usage:read",
            ],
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
    os.environ["NEXUS_MASTER_KEK"] = MASTER_KEK_STR
    os.environ["NEXUS_KMS_BACKEND"] = "local_dev"
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = PostgresModelRepository(
        pg_uri=db_urls["app_url"],
        maintenance_pg_uri=db_urls["maint_url"],
        master_kek=MASTER_KEK_STR.encode("utf-8"),
        authenticator=auth,
        use_pool=False,
    )
    or_requests: List[Dict[str, Any]] = []
    or_mode = {"tool_id": None}
    n8n_mode = {"state": "ok"}

    def or_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        or_requests.append(body)
        if or_mode["tool_id"]:
            tc = or_mode["tool_id"]
            or_mode["tool_id"] = None
            return httpx.Response(
                200,
                json={
                    "id": "or-3d11-tool",
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": "Approval needed.",
                                "tool_calls": [
                                    {
                                        "id": tc,
                                        "type": "function",
                                        "function": {"name": "n8n:refund_customer", "arguments": '{"amount": 42}'},
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "or-3d11-text",
                "model": body["model"],
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "Ack"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    def n8n_handler(req: Any, t: float) -> bytes:
        if n8n_mode["state"] == "timeout":
            raise TimeoutError("simulated timeout")
        return b'{"ok": true}'

    mm = ModelManager(
        persistence=repo,
        pricing_catalogue=PricingCatalogue(),
        execution_mode=ExecutionMode.LIVE_ONLY,
        require_persistence=True,
        allow_direct_provider_fallback=False,
        register_default_openrouter=True,
    )
    mm.register_adapter(ProviderType.OPENROUTER, OpenRouterAdapter(http_transport=httpx.MockTransport(or_handler)))
    n8n_bridge = N8NWorkflowBridge(
        webhook_url="https://n8n.example.com/webhook/agent",
        mock_mode=False,
        strict_mode=True,
        max_retries=0,
        signing_secret=N8N_SECRET,
        dns_resolver=lambda host: ["93.184.216.34"],
        http_transport=n8n_handler,
    )
    deps = ControlPlaneDependencies(
        authenticator=auth,
        model_repo=repo,
        control_store=repo,
        model_manager=mm,
        n8n_bridge=n8n_bridge,
        strict_mode=True,
        require_livekit_dispatch=False,
    )
    return TestClient(create_control_plane_app(deps, mount_static_ui=True)), repo, or_requests, or_mode, n8n_mode


def test_01_full_platform_workflow_and_ops_consistency(isolated_3d11_db):
    client, repo, or_requests, or_mode, _ = _build_app(isolated_3d11_db)
    tenant_a = _uid("tenant-3d11-a")
    secret_a = "sk-or-v1-3d11-secret-a"
    repo.store_tenant_credential(tenant_id=tenant_a, provider="openrouter", raw_api_key=secret_a)
    repo.upsert_model_config(tenant_a, {"model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True})

    hdr_user = {"Authorization": f"Bearer {_make_token(tenant_a, principal_id='user-3d11')}"}
    hdr_app = {"Authorization": f"Bearer {_make_token(tenant_a, principal_id='approver-3d11')}"}
    hdr_exec = {
        "Authorization": f"Bearer {_make_token(tenant_a, principal_id='exec-3d11', permissions=['tool:execute', 'tool:read'])}"
    }

    # 1. Whoami endpoint used by /agents, /chat, and /ops
    who = client.get("/api/v1/runtime/whoami", headers=hdr_user)
    assert who.status_code == 200
    assert who.json()["tenant_id"] == tenant_a

    # 2-5. Create, configure (prompt + MCP + n8n policy), and enable agent
    ag_id = _uid("ag-3d11")
    r_cr = client.post(
        "/api/v1/agents",
        json={
            "agent_id": ag_id,
            "name": "Stage 3D.11 Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "v1 prompt",
            "enabled": False,
            "voice_config": {
                "enabled_tools": ["crm_lookup"],
                "n8n_workflows": ["refund_customer"],
                "n8n_webhook_url": "https://n8n.example.com/webhook/agent",
                "n8n_workflow_policies": {
                    "refund_customer": {"enabled": True, "risk_level": "destructive_financial", "requires_human_approval": True}
                },
            },
        },
        headers=hdr_user,
    )
    assert r_cr.status_code == 200
    v1 = r_cr.json()["agent"]["version"]
    assert client.patch(f"/api/v1/agents/{ag_id}", json={"system_prompt": "v2 prompt", "expected_version": v1}, headers=hdr_user,).status_code in (200, 409)
    # Enable first, then update prompt so allow_disabled_update isn't needed
    assert client.post(f"/api/v1/agents/{ag_id}/enable", json={"expected_version": v1}, headers=hdr_user).status_code == 200
    v2 = client.get(f"/api/v1/agents/{ag_id}", headers=hdr_user).json()["agent"]["version"]
    assert client.patch(f"/api/v1/agents/{ag_id}", json={"system_prompt": "v2 prompt", "expected_version": v2}, headers=hdr_user).status_code == 200

    # 6-9. Create session, exchange messages, rediscover session
    sid = client.post("/api/v1/text/sessions", json={"agent_id": ag_id}, headers=hdr_user).json()["session"]["session_id"]
    assert client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "Turn 1"}, headers=hdr_user).status_code == 200
    assert or_requests[-1]["messages"][0]["content"] == "v2 prompt"
    assert client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "Turn 2"}, headers=hdr_user).status_code == 200
    assert any(s["session_id"] == sid for s in client.get("/api/v1/text/sessions", headers=hdr_user).json()["sessions"])

    # 10-13. Trigger tool, distinct-principal approve, tool:execute, verify persistence
    tc = _uid("tc-3d11")
    or_mode["tool_id"] = tc
    assert client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "Refund"}, headers=hdr_user).status_code == 200
    # Self-approval blocked (401 ERR_UNAUTHORIZED_APPROVER)
    r_self = client.post(f"/api/v1/tools/{tc}/approve", json={"expected_tool_name": "refund_customer"}, headers=hdr_user)
    assert r_self.status_code == 401
    assert "Separation of duties" in r_self.json()["detail"]["message"]
    assert client.post(f"/api/v1/tools/{tc}/approve", json={"expected_tool_name": "refund_customer"}, headers=hdr_app).status_code == 200
    r_ex = client.post(f"/api/v1/tools/{tc}/execute", headers=hdr_exec)
    assert r_ex.status_code == 200 and r_ex.json()["status"] == "COMMITTED"

    # 14. Inspect usage & ops summary consistency (and zero secret leakage)
    ops = client.get("/api/v1/ops/summary", headers=hdr_user).json()
    assert ops["agents"]["enabled"] == 1
    assert ops["sessions"]["active"] == 1
    assert ops["executions"]["committed"] == 1
    assert ops["usage"]["total_requests"] == 3
    assert ops["usage"]["total_tokens"] == 45
    assert secret_a not in str(ops)
    assert "encrypted_arguments" not in str(ops)

    # 15. Disable agent -> blocks new sessions & turns, reflected in /ops
    v3 = client.get(f"/api/v1/agents/{ag_id}", headers=hdr_user).json()["agent"]["version"]
    assert client.post(f"/api/v1/agents/{ag_id}/disable", json={"expected_version": v3}, headers=hdr_user).status_code == 200
    assert client.post("/api/v1/text/sessions", json={"agent_id": ag_id}, headers=hdr_user).status_code == 403
    assert client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "While disabled"}, headers=hdr_user).status_code in (403, 409)
    ops2 = client.get("/api/v1/ops/summary", headers=hdr_user).json()
    assert ops2["agents"]["disabled"] == 1 and ops2["agents"]["enabled"] == 0


def test_02_cross_dashboard_consistency_isolation_and_unknown_safety(isolated_3d11_db):
    client, repo, _, or_mode, n8n_mode = _build_app(isolated_3d11_db)

    # Cross-dashboard static integration checks (/agents, /chat, /ops)
    for page in ("/agents", "/chat", "/ops"):
        r_p = client.get(page)
        assert r_p.status_code == 200
        assert 'href="/agents"' in r_p.text
        assert 'href="/chat"' in r_p.text
        assert 'href="/ops"' in r_p.text
        assert 'href="/"' in r_p.text

    for js_path in ("/agents.js", "/chat.js", "/ops.js"):
        js = client.get(js_path).text
        assert "/api/v1/runtime/whoami" in js
        assert "/api/v1/auth/whoami" not in js
        assert "localStorage" not in js
        assert "sessionStorage" not in js
        assert "innerHTML" not in js

    ops_js = client.get("/ops.js").text
    assert "resetToUnauthenticated" in ops_js
    assert '"feedback-banner " + (kind === "error" ? "error" : "success")' in ops_js

    # Two-tenant isolation & UNKNOWN safety
    t_a = _uid("tenant-3d11-iso-a")
    t_b = _uid("tenant-3d11-iso-b")
    for tid in (t_a, t_b):
        repo.store_tenant_credential(tenant_id=tid, provider="openrouter", raw_api_key=f"sk-or-v1-{tid}")
        repo.upsert_model_config(tid, {"model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True})

    hdr_a = {"Authorization": f"Bearer {_make_token(t_a, principal_id='ua')}"}
    hdr_a_app = {"Authorization": f"Bearer {_make_token(t_a, principal_id='aa')}"}
    hdr_b = {"Authorization": f"Bearer {_make_token(t_b, principal_id='ub')}"}

    ag = _uid("ag-3d11-iso")
    repo.upsert_agent(
        t_a,
        {
            "agent_id": ag,
            "name": "Iso Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Iso.",
            "enabled": True,
            "voice_config": {
                "n8n_workflows": ["refund_customer"],
                "n8n_webhook_url": "https://n8n.example.com/webhook/agent",
                "n8n_workflow_policies": {
                    "refund_customer": {"enabled": True, "risk_level": "destructive_financial", "requires_human_approval": True}
                },
            },
        },
    )
    sid = client.post("/api/v1/text/sessions", json={"agent_id": ag}, headers=hdr_a).json()["session"]["session_id"]
    tc_unk = _uid("tc-3d11-unk")
    or_mode["tool_id"] = tc_unk
    assert client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "Refund"}, headers=hdr_a).status_code == 200
    assert client.post(f"/api/v1/tools/{tc_unk}/approve", json={"expected_tool_name": "refund_customer"}, headers=hdr_a_app).status_code == 200
    n8n_mode["state"] = "timeout"
    assert client.post(f"/api/v1/tools/{tc_unk}/execute", headers=hdr_a).json()["status"] == "UNKNOWN"
    assert client.post(f"/api/v1/tools/{tc_unk}/execute", headers=hdr_a).status_code == 409

    ops_a = client.get("/api/v1/ops/summary", headers=hdr_a).json()
    assert ops_a["executions"]["unknown"] == 1

    # Tenant B sees zero resources of Tenant A
    assert client.get(f"/api/v1/agents/{ag}", headers=hdr_b).status_code == 404
    assert client.get(f"/api/v1/text/sessions/{sid}/history", headers=hdr_b).status_code == 404
    assert client.get(f"/api/v1/tools/{tc_unk}", headers=hdr_b).status_code == 404
    ops_b = client.get("/api/v1/ops/summary", headers=hdr_b).json()
    assert ops_b["agents"]["total"] == 0 and ops_b["sessions"]["total"] == 0 and ops_b["executions"]["total"] == 0
