"""
Stage 3D.2: Text-Agent Product Capabilities & Agent Management E2E Tests (Offline)
Runs against isolated PostgreSQL test DB `nexus_step2e_test` (never touches `nexus_telephony`).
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
from src.core.model_manager import ExecutionMode, ModelManager, ModelMetadata, ModelLifecycle, ModelPricing, ProviderType
from src.core.model_persistence import PostgresModelRepository
from src.core.pricing_catalogue import PricingCatalogue
from src.core.schema_migrations import apply_schema_migrations
from src.tools.mcp_bridge import MCPToolBridge, TenantScopedMCPRegistry
from src.tools.n8n_bridge import N8NWorkflowBridge
from src.web.server import ControlPlaneDependencies, create_control_plane_app

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"

SIGNING_KEY = "stage3d2-test-signing-key-at-least-32-bytes!"
N8N_SECRET = "stage3d2-n8n-webhook-secret-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d2_db():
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


def _make_token(tenant_id: str, principal_id: str = "admin-3d2") -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": principal_id,
            "tenant_id": tenant_id,
            "permissions": [
                "agent:read",
                "agent:write",
                "model:read",
                "model:write",
                "tool:read",
                "tool:execute",
                "tool:approve",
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


def _make_repo(db_urls: Dict[str, str], auth: Optional[Any] = None) -> PostgresModelRepository:
    os.environ["NEXUS_MASTER_KEK"] = MASTER_KEK_STR
    os.environ["NEXUS_KMS_BACKEND"] = "local_dev"
    return PostgresModelRepository(
        pg_uri=db_urls["app_url"],
        maintenance_pg_uri=db_urls["maint_url"],
        master_kek=MASTER_KEK_STR.encode("utf-8"),
        authenticator=auth,
        use_pool=False,
    )


def test_01_02_03_04_agent_creation_validation_allowlist_and_secret_redaction(isolated_3d2_db):
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = _make_repo(isolated_3d2_db, auth=auth)
    tenant_a = _uid("tenant-3d2-a")
    tenant_b = _uid("tenant-3d2-b")

    mm = ModelManager(
        persistence=repo,
        pricing_catalogue=PricingCatalogue(),
        execution_mode=ExecutionMode.LIVE_ONLY,
        require_persistence=True,
        allow_direct_provider_fallback=False,
        register_default_openrouter=True,
    )
    mm.tenant_allowlists[tenant_a] = {"text-only/model"}
    mm.tenant_allowed_credential_modes[tenant_a] = {"TENANT"}
    mm.register_model(
        ModelMetadata(
            model_id="text-only/model",
            provider=ProviderType.OPENROUTER,
            display_name="Text Only Model",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=32000,
            max_output_tokens=4096,
            pricing=ModelPricing(0.1, 0.05, 0.2),
            supports_tools=True,
            is_voice_certified=False,
        )
    )
    deps = ControlPlaneDependencies(
        authenticator=auth,
        model_repo=repo,
        control_store=repo,
        model_manager=mm,
        strict_mode=True,
        require_livekit_dispatch=False,
    )
    client = TestClient(create_control_plane_app(deps))
    hdr_a = {"Authorization": f"Bearer {_make_token(tenant_a)}"}
    hdr_b = {"Authorization": f"Bearer {_make_token(tenant_b)}"}

    # Tenant-spoofing rejected
    r_spoof = client.post(
        "/api/v1/agents",
        json={"agent_id": "ag-1", "name": "A1", "model_id": "text-only/model", "credential_mode": "TENANT", "tenant_id": tenant_b},
        headers=hdr_a,
    )
    assert r_spoof.status_code == 403

    # Disallowed credential_mode rejected
    r_cm = client.post(
        "/api/v1/agents",
        json={"agent_id": "ag-1", "name": "A1", "model_id": "text-only/model", "credential_mode": "CENTRAL"},
        headers=hdr_a,
    )
    assert r_cm.status_code == 403

    # Disallowed model rejected
    r_mod = client.post(
        "/api/v1/agents",
        json={"agent_id": "ag-1", "name": "A1", "model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT"},
        headers=hdr_a,
    )
    assert r_mod.status_code == 403

    # Voice-channel agent using non-voice-certified model rejected in strict mode
    r_voice_cert = client.post(
        "/api/v1/agents",
        json={
            "agent_id": "ag-v",
            "name": "Voice Ag",
            "model_id": "text-only/model",
            "credential_mode": "TENANT",
            "voice_config": {"channel": "voice", "stt_provider": "deepgram"},
        },
        headers=hdr_a,
    )
    assert r_voice_cert.status_code == 400

    # Text-first agent with non-voice-certified model succeeds in strict mode + redacts secrets
    r_ok = client.post(
        "/api/v1/agents",
        json={
            "agent_id": "ag-text",
            "name": "Text Support",
            "description": "Handles order inquiries",
            "model_id": "text-only/model",
            "credential_mode": "TENANT",
            "create_only": True,
            "voice_config": {"api_key": "sk-or-v1-should-be-redacted"},
        },
        headers=hdr_a,
    )
    assert r_ok.status_code == 200, r_ok.text
    ag = r_ok.json()["agent"]
    assert ag["description"] == "Handles order inquiries"
    assert ag["version"] == 1
    assert "sk-or-v1-should-be-redacted" not in json.dumps(ag)

    # Duplicate create_only rejected with 409
    r_dup = client.post(
        "/api/v1/agents",
        json={
            "agent_id": "ag-text",
            "name": "Dup",
            "model_id": "text-only/model",
            "credential_mode": "TENANT",
            "create_only": True,
        },
        headers=hdr_a,
    )
    assert r_dup.status_code == 409

    # Cross-tenant isolation on GET, PUT, enable/disable/revoke/status/audit
    assert client.get("/api/v1/agents/ag-text", headers=hdr_b).status_code == 404
    assert client.put("/api/v1/agents/ag-text", json={"name": "Hack"}, headers=hdr_b).status_code == 404
    assert client.get("/api/v1/agents/ag-text/status", headers=hdr_b).status_code == 404
    assert client.post("/api/v1/agents/ag-text/revoke", json={}, headers=hdr_b).status_code == 404

    # Audit endpoint redacts secrets
    r_aud = client.get("/api/v1/agents/ag-text/audit", headers=hdr_a)
    assert r_aud.status_code == 200
    assert "sk-or-v1-should-be-redacted" not in r_aud.text


def test_05_06_07_e2e_agent_lifecycle_text_conversation_tools_and_non_weakening(isolated_3d2_db):
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = _make_repo(isolated_3d2_db, auth=auth)
    tenant_id = _uid("tenant-3d2-e2e")
    agent_id = _uid("agent-3d2-e2e")
    webhook_url = "https://n8n.example.com/webhook/agent"

    repo.store_tenant_credential(tenant_id=tenant_id, provider="openrouter", raw_api_key="sk-or-v1-stage3d2-secret")
    repo.upsert_model_config(tenant_id, {"model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True})

    reg = TenantScopedMCPRegistry()
    reg.register_server_tools(
        tenant_id=tenant_id,
        server_id="srv-3d2",
        tools={
            "lookup_order": {
                "description": "Lookup order",
                "risk_level": "read_only",
                "input_schema": {"type": "object", "properties": {"order_id": {"type": "string"}}},
                "handler": lambda order_id="": {"order_id": order_id, "state": "PACKED"},
            },
            "forbidden_tool": {
                "description": "Not in agent enabled_tools",
                "risk_level": "read_only",
                "input_schema": {"type": "object", "properties": {}},
                "handler": lambda **kw: {"secret": True},
            },
        },
    )
    mcp_bridge = MCPToolBridge(enabled_tools=["lookup_order"], registry=reg, strict_mode=True)
    n8n_bridge = N8NWorkflowBridge(
        webhook_url=webhook_url,
        mock_mode=False,
        strict_mode=True,
        signing_secret=N8N_SECRET,
        dns_resolver=lambda host: ["93.184.216.34"],
        http_transport=lambda req, t: b'{"ok": true}',
    )

    seen_system_prompts: List[str] = []
    seen_tools: List[List[str]] = []
    call_idx = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        body = json.loads(request.content.decode("utf-8"))
        seen_system_prompts.append(body["messages"][0]["content"])
        seen_tools.append([t["function"]["name"] for t in body.get("tools", [])])
        if call_idx == 1:
            return httpx.Response(
                200,
                json={
                    "id": "or-3d2-1",
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [{"id": _uid("tc-3d2"), "type": "function", "function": {"name": "lookup_order", "arguments": '{"order_id": "ORD-7"}'}}],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16},
                },
            )
        return httpx.Response(
            200,
            json={
                "id": f"or-3d2-{call_idx}",
                "model": body["model"],
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "Done"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16},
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
    mm.register_adapter(ProviderType.OPENROUTER, OpenRouterAdapter(http_transport=httpx.MockTransport(handler)))

    deps = ControlPlaneDependencies(
        authenticator=auth,
        model_repo=repo,
        control_store=repo,
        model_manager=mm,
        mcp_bridge=mcp_bridge,
        n8n_bridge=n8n_bridge,
        strict_mode=True,
        require_livekit_dispatch=False,
    )
    client = TestClient(create_control_plane_app(deps))
    headers = {"Authorization": f"Bearer {_make_token(tenant_id)}"}

    # 1. Create agent via API
    r_create = client.post(
        "/api/v1/agents",
        json={
            "agent_id": agent_id,
            "name": "Lifecycle Agent",
            "description": "v1",
            "system_prompt": "Prompt v1",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "create_only": True,
            "voice_config": {
                "enabled_tools": ["lookup_order"],
                "mcp_servers": ["srv-3d2"],
                "n8n_workflows": ["refund_customer"],
                "n8n_webhook_url": webhook_url,
                "n8n_workflow_policies": {
                    "refund_customer": {"enabled": True, "risk_level": "destructive_financial", "requires_human_approval": True}
                },
            },
        },
        headers=headers,
    )
    assert r_create.status_code == 200, r_create.text
    assert r_create.json()["agent"]["version"] == 1

    # 2. Start text session & run turn 1 (MCP tool)
    sid = client.post("/api/v1/text/sessions", json={"agent_id": agent_id}, headers=headers).json()["session"]["session_id"]
    r_t1 = client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "Check ORD-7"}, headers=headers)
    assert r_t1.status_code == 200
    assert r_t1.json()["tool_results"][0]["status"] == "COMMITTED"
    assert seen_system_prompts[0] == "Prompt v1"
    assert set(seen_tools[0]) == {"lookup_order", "n8n:refund_customer"}  # forbidden_tool excluded

    # 3. Attempt approval policy weakening -> rejected 400
    r_weaken = client.put(
        f"/api/v1/agents/{agent_id}",
        json={
            "expected_version": 1,
            "voice_config": {
                "n8n_workflows": ["refund_customer"],
                "n8n_webhook_url": webhook_url,
                "n8n_workflow_policies": {
                    "refund_customer": {"enabled": True, "risk_level": "low", "requires_human_approval": False}
                },
            },
        },
        headers=headers,
    )
    assert r_weaken.status_code == 400

    # 4. Valid update with expected_version=1 -> version=2, stale version=1 rejected 409
    r_upd = client.put(
        f"/api/v1/agents/{agent_id}",
        json={"system_prompt": "Prompt v2", "description": "v2", "expected_version": 1},
        headers=headers,
    )
    assert r_upd.status_code == 200
    assert r_upd.json()["agent"]["version"] == 2
    assert r_upd.json()["agent"]["description"] == "v2"

    r_stale = client.put(f"/api/v1/agents/{agent_id}", json={"system_prompt": "Stale", "expected_version": 1}, headers=headers)
    assert r_stale.status_code == 409

    # 5. Next turn picks up updated system_prompt ("Prompt v2")
    r_t2 = client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "Hi again"}, headers=headers)
    assert r_t2.status_code == 200
    assert seen_system_prompts[-1] == "Prompt v2"

    # 6. Disable blocks new sessions & active turns; enable restores
    assert client.post(f"/api/v1/agents/{agent_id}/disable", json={"expected_version": 2}, headers=headers).status_code == 200
    assert client.post("/api/v1/text/sessions", json={"agent_id": agent_id}, headers=headers).status_code == 403
    assert client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "While disabled"}, headers=headers).status_code == 403
    assert client.post(f"/api/v1/agents/{agent_id}/enable", json={"expected_version": 3}, headers=headers).status_code == 200

    # 7. Revoke blocks active turn & cannot be re-enabled
    assert client.post(f"/api/v1/agents/{agent_id}/revoke", json={"reason": "Security incident", "expected_version": 4}, headers=headers).status_code == 200
    assert client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "After revoke"}, headers=headers).status_code == 403
    assert client.post(f"/api/v1/agents/{agent_id}/enable", json={}, headers=headers).status_code == 409
