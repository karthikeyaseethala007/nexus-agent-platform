"""
Stage 3D.10: Conversation UX Completion & Session Lifecycle Polish Tests (Offline)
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

SIGNING_KEY = "stage3d10-test-signing-key-at-least-32-bytes!"
N8N_SECRET = "stage3d10-n8n-webhook-secret-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d10_db():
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


def _make_token(tenant_id: str, *, principal_id: str = "user-3d10", permissions: Optional[List[str]] = None) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": principal_id,
            "tenant_id": tenant_id,
            "permissions": permissions
            if permissions is not None
            else ["agent:read", "agent:write", "model:read", "tool:read", "tool:execute", "tool:approve"],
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
    or_mode = {"tool_id": None}

    def or_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        last_user = next((m["content"] for m in reversed(body["messages"]) if m["role"] == "user"), "")
        if or_mode["tool_id"]:
            tc = or_mode["tool_id"]
            or_mode["tool_id"] = None
            return httpx.Response(
                200,
                json={
                    "id": "or-3d10-tool",
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": "Needs approval.",
                                "tool_calls": [
                                    {
                                        "id": tc,
                                        "type": "function",
                                        "function": {"name": "n8n:refund_customer", "arguments": '{"amount": 25}'},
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
                "id": "or-3d10",
                "model": body["model"],
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": f"Reply: {last_user}"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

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
        http_transport=lambda req, t: b'{"ok": true}',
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
    return TestClient(create_control_plane_app(deps, mount_static_ui=True)), repo, or_mode


def test_01_session_switching_refresh_rediscovery_and_approval_intact(isolated_3d10_db):
    client, repo, or_mode = _build_app(isolated_3d10_db)
    tenant = _uid("tenant-3d10")
    repo.store_tenant_credential(tenant_id=tenant, provider="openrouter", raw_api_key="sk-or-v1-3d10")
    repo.upsert_model_config(tenant, {"model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True})
    ag = _uid("ag-3d10")
    repo.upsert_agent(
        tenant,
        {
            "agent_id": ag,
            "name": "UX Polish Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Helpful.",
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

    hdr = {"Authorization": f"Bearer {_make_token(tenant, principal_id='user-a')}"}
    hdr_app = {"Authorization": f"Bearer {_make_token(tenant, principal_id='approver-a')}"}

    # Start two conversations and keep histories isolated
    s1 = client.post("/api/v1/text/sessions", json={"agent_id": ag}, headers=hdr).json()["session"]["session_id"]
    assert client.post(f"/api/v1/text/sessions/{s1}/messages", json={"message": "Alpha"}, headers=hdr).status_code == 200

    s2 = client.post("/api/v1/text/sessions", json={"agent_id": ag}, headers=hdr).json()["session"]["session_id"]
    assert client.post(f"/api/v1/text/sessions/{s2}/messages", json={"message": "Beta"}, headers=hdr).status_code == 200

    # Simulate page refresh: rediscover both sessions via server-side list without tenant_id leak
    listed = client.get("/api/v1/text/sessions", headers=hdr).json()
    assert "tenant_id" not in listed
    ids = [s["session_id"] for s in listed["sessions"]]
    assert s1 in ids and s2 in ids
    assert all("tenant_id" not in s for s in listed["sessions"])

    # Select S1, inspect history, continue S1, and verify S2 stays clean
    h1 = client.get(f"/api/v1/text/sessions/{s1}/history", headers=hdr).json()
    assert [t["content"] for t in h1["turns"]] == ["Alpha", "Reply: Alpha"]
    assert client.post(f"/api/v1/text/sessions/{s1}/messages", json={"message": "Alpha-2"}, headers=hdr).status_code == 200
    h2 = client.get(f"/api/v1/text/sessions/{s2}/history", headers=hdr).json()
    assert [t["content"] for t in h2["turns"]] == ["Beta", "Reply: Beta"]

    # End S1 and confirm status updates in session list and rejects new turns
    assert client.post(f"/api/v1/text/sessions/{s1}/end", json={"reason": "DONE"}, headers=hdr).status_code == 200
    listed2 = client.get("/api/v1/text/sessions", headers=hdr).json()["sessions"]
    s1_meta = next(s for s in listed2 if s["session_id"] == s1)
    assert s1_meta["lifecycle_state"] == "TERMINATED"
    assert client.post(f"/api/v1/text/sessions/{s1}/messages", json={"message": "After end"}, headers=hdr).status_code == 409

    # Existing approval + execute continuation remains intact on S2
    tc = _uid("tc-3d10")
    or_mode["tool_id"] = tc
    r_tool = client.post(f"/api/v1/text/sessions/{s2}/messages", json={"message": "Refund"}, headers=hdr)
    assert r_tool.status_code == 200 and r_tool.json()["tool_results"][0]["status"] == "PENDING_APPROVAL"
    assert client.post(f"/api/v1/tools/{tc}/approve", json={"expected_tool_name": "refund_customer"}, headers=hdr_app).status_code == 200
    r_ex = client.post(f"/api/v1/tools/{tc}/execute", headers=hdr)
    assert r_ex.status_code == 200 and r_ex.json()["status"] == "COMMITTED"


def test_02_chat_js_ux_polish_and_safety_checks(isolated_3d10_db):
    client, _, _ = _build_app(isolated_3d10_db)
    r_html = client.get("/chat")
    assert r_html.status_code == 200
    r_js = client.get("/chat.js")
    assert r_js.status_code == 200
    js = r_js.text
    assert "resetToUnauthenticated" in js
    assert "new Set(state.sessions.map" in js
    assert "(read-only)" in js
    assert "loadSessionsPage(true)" in js
    assert "localStorage" not in js
    assert "sessionStorage" not in js
    assert "innerHTML" not in js
