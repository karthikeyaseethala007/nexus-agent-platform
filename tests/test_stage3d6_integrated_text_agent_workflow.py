"""
Stage 3D.6: Integrated Text-Agent Platform Workflow E2E Tests (Offline)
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

SIGNING_KEY = "stage3d6-test-signing-key-at-least-32-bytes!"
N8N_SECRET = "stage3d6-n8n-webhook-secret-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d6_db():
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
            else ["agent:read", "agent:write", "model:read", "tool:read", "tool:execute", "tool:approve", "tool:reject"],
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
    n8n_dispatches: List[Dict[str, Any]] = []
    or_mode = {"tool_call_id": None}
    n8n_mode = {"state": "ok"}

    def or_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        or_requests.append(body)
        tc_id = or_mode["tool_call_id"]
        if tc_id:
            or_mode["tool_call_id"] = None
            return httpx.Response(
                200,
                json={
                    "id": "or-3d6-tool",
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": "I need human approval to issue the refund.",
                                "tool_calls": [
                                    {
                                        "id": tc_id,
                                        "type": "function",
                                        "function": {
                                            "name": "n8n:refund_customer",
                                            "arguments": '{"amount": 325, "currency": "USD"}',
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "or-3d6-text",
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "Hello from Nexus text agent."},
                    }
                ],
                "usage": {"prompt_tokens": 15, "completion_tokens": 8, "total_tokens": 23},
            },
        )

    def n8n_handler(req: Any, t: float) -> bytes:
        raw = getattr(req, "data", b"")
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
        n8n_dispatches.append(
            {
                "headers": {k.lower(): v for k, v in (getattr(req, "headers", {}) or {}).items()},
                "body": parsed,
            }
        )
        if n8n_mode["state"] == "timeout":
            raise TimeoutError("simulated n8n timeout")
        return b'{"refunded": true, "receipt": "rcpt-3d6"}'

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
    client = TestClient(create_control_plane_app(deps, mount_static_ui=True))
    return client, repo, or_requests, n8n_dispatches, or_mode, n8n_mode


def test_01_end_to_end_integrated_text_agent_workflow_and_navigation(isolated_3d6_db):
    client, repo, or_requests, n8n_dispatches, or_mode, _ = _build_app(isolated_3d6_db)
    tenant_a = _uid("tenant-a")
    repo.store_tenant_credential(tenant_id=tenant_a, provider="openrouter", raw_api_key="sk-or-v1-3d6-a")
    repo.upsert_model_config(tenant_a, {"model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True})

    # Navigation & frontend hygiene checks
    for page in ("/agents", "/chat"):
        r_page = client.get(page)
        assert r_page.status_code == 200
        assert 'href="/agents"' in r_page.text
        assert 'href="/chat"' in r_page.text
        assert 'href="/"' in r_page.text

    for js_path in ("/agents.js", "/chat.js"):
        r_js = client.get(js_path)
        assert r_js.status_code == 200
        assert "localStorage" not in r_js.text
        assert "sessionStorage" not in r_js.text

    # Unauthenticated calls rejected
    assert client.get("/api/v1/agents").status_code == 401
    assert client.get("/api/v1/text/sessions").status_code == 401

    hdr_req = {"Authorization": f"Bearer {_make_token(tenant_a, principal_id='user-a')}"}
    hdr_app = {"Authorization": f"Bearer {_make_token(tenant_a, principal_id='approver-a')}"}
    hdr_exec = {
        "Authorization": f"Bearer {_make_token(tenant_a, principal_id='exec-a', permissions=['tool:execute', 'tool:read'])}"
    }

    # 1-4. Create, configure, and enable agent
    agent_id = _uid("ag-3d6")
    r_create = client.post(
        "/api/v1/agents",
        json={
            "agent_id": agent_id,
            "name": "Integrated Support Agent",
            "description": "Stage 3D.6 integrated agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Original instructions v1.",
            "enabled": False,
            "voice_config": {
                "n8n_workflows": ["refund_customer"],
                "n8n_webhook_url": "https://n8n.example.com/webhook/agent",
                "n8n_workflow_policies": {
                    "refund_customer": {"enabled": True, "risk_level": "destructive_financial", "requires_human_approval": True}
                },
            },
        },
        headers=hdr_req,
    )
    assert r_create.status_code == 200, r_create.text
    v1 = r_create.json()["agent"]["version"]

    # Disabled agent cannot start a session
    assert client.post("/api/v1/text/sessions", json={"agent_id": agent_id}, headers=hdr_req).status_code == 403

    # Enable agent
    r_en = client.post(f"/api/v1/agents/{agent_id}/enable", json={"expected_version": v1}, headers=hdr_req)
    assert r_en.status_code == 200, r_en.text
    assert any(a["agent_id"] == agent_id for a in client.get("/api/v1/agents", headers=hdr_req).json()["agents"])

    # 5-7. Create conversation, send message, receive assistant response
    r_sess = client.post("/api/v1/text/sessions", json={"agent_id": agent_id}, headers=hdr_req)
    assert r_sess.status_code == 200, r_sess.text
    sid = r_sess.json()["session"]["session_id"]

    r_m1 = client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "Hi"}, headers=hdr_req)
    assert r_m1.status_code == 200, r_m1.text
    assert r_m1.json()["reply"] == "Hello from Nexus text agent."
    assert or_requests[-1]["messages"][0]["content"] == "Original instructions v1."

    # 8-9. Trigger tool requiring human approval & verify in conversation history
    tc_id = _uid("tc-3d6")
    or_mode["tool_call_id"] = tc_id
    r_m2 = client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "Refund $325"}, headers=hdr_req)
    assert r_m2.status_code == 200, r_m2.text
    assert r_m2.json()["tool_results"][0]["status"] == "PENDING_APPROVAL"

    r_hist = client.get(f"/api/v1/text/sessions/{sid}/history", headers=hdr_req)
    assert r_hist.status_code == 200
    turns = r_hist.json()["turns"]
    assert any(t.get("tool_execution_id") == tc_id for t in turns)

    # 10-13. Approve with distinct principal, execute with tool:execute, verify encrypted server-side args used
    assert (
        client.post(f"/api/v1/tools/{tc_id}/approve", json={"expected_tool_name": "refund_customer"}, headers=hdr_app).status_code
        == 200
    )
    r_exec = client.post(f"/api/v1/tools/{tc_id}/execute", headers=hdr_exec)
    assert r_exec.status_code == 200, r_exec.text
    assert r_exec.json()["status"] == "COMMITTED"
    assert len(n8n_dispatches) == 1
    assert n8n_dispatches[0]["body"]["data"] == {"amount": 325, "currency": "USD"}
    assert n8n_dispatches[0]["headers"]["x-idempotency-key"] == f"n8n-{tc_id}"

    # 14. Reload conversation & tool status
    r_tool = client.get(f"/api/v1/tools/{tc_id}", headers=hdr_req)
    assert r_tool.status_code == 200
    assert r_tool.json()["execution"]["status"] == "COMMITTED"
    assert any(s["session_id"] == sid for s in client.get("/api/v1/text/sessions", headers=hdr_req).json()["sessions"])

    # Duplicate execution request rejected (409)
    assert client.post(f"/api/v1/tools/{tc_id}/execute", headers=hdr_exec).status_code == 409

    # 15-16. Terminate session & verify further messages/executions rejected
    assert client.post(f"/api/v1/text/sessions/{sid}/end", json={"reason": "DONE"}, headers=hdr_req).status_code == 200
    assert client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "After end"}, headers=hdr_req).status_code == 409


def test_02_tenant_isolation_prompt_update_expiry_and_unknown_safety(isolated_3d6_db):
    client, repo, or_requests, n8n_dispatches, or_mode, n8n_mode = _build_app(isolated_3d6_db)
    tenant_a = _uid("tenant-iso-a")
    tenant_b = _uid("tenant-iso-b")
    for tid in (tenant_a, tenant_b):
        repo.store_tenant_credential(tenant_id=tid, provider="openrouter", raw_api_key=f"sk-or-v1-{tid}")
        repo.upsert_model_config(tid, {"model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True})

    hdr_a = {"Authorization": f"Bearer {_make_token(tenant_a, principal_id='user-a')}"}
    hdr_a_app = {"Authorization": f"Bearer {_make_token(tenant_a, principal_id='app-a')}"}
    hdr_b = {"Authorization": f"Bearer {_make_token(tenant_b, principal_id='user-b')}"}

    ag_a = _uid("ag-iso-a")
    r_ag = client.post(
        "/api/v1/agents",
        json={
            "agent_id": ag_a,
            "name": "Tenant A Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Prompt v1.",
            "enabled": True,
            "voice_config": {
                "n8n_workflows": ["refund_customer"],
                "n8n_webhook_url": "https://n8n.example.com/webhook/agent",
                "n8n_workflow_policies": {
                    "refund_customer": {"enabled": True, "risk_level": "destructive_financial", "requires_human_approval": True}
                },
            },
        },
        headers=hdr_a,
    )
    assert r_ag.status_code == 200
    ver = r_ag.json()["agent"]["version"]

    sid_a = client.post("/api/v1/text/sessions", json={"agent_id": ag_a}, headers=hdr_a).json()["session"]["session_id"]

    # Prompt update takes effect on subsequent turn
    r_upd = client.patch(f"/api/v1/agents/{ag_a}", json={"system_prompt": "Prompt v2.", "expected_version": ver}, headers=hdr_a)
    assert r_upd.status_code == 200
    assert client.post(f"/api/v1/text/sessions/{sid_a}/messages", json={"message": "Check prompt"}, headers=hdr_a).status_code == 200
    assert or_requests[-1]["messages"][0]["content"] == "Prompt v2."

    # Trigger tool for cross-tenant + UNKNOWN checks
    tc_unk = _uid("tc-iso-unk")
    or_mode["tool_call_id"] = tc_unk
    assert client.post(f"/api/v1/text/sessions/{sid_a}/messages", json={"message": "Refund"}, headers=hdr_a).status_code == 200

    # Tenant B isolation across agents, sessions, history, tool status, approval, continuation
    assert not any(a["agent_id"] == ag_a for a in client.get("/api/v1/agents", headers=hdr_b).json()["agents"])
    assert client.get(f"/api/v1/agents/{ag_a}", headers=hdr_b).status_code == 404
    assert client.post("/api/v1/text/sessions", json={"agent_id": ag_a}, headers=hdr_b).status_code == 403
    assert not any(s["session_id"] == sid_a for s in client.get("/api/v1/text/sessions", headers=hdr_b).json()["sessions"])
    assert client.get(f"/api/v1/text/sessions/{sid_a}/history", headers=hdr_b).status_code == 404
    assert client.post(f"/api/v1/text/sessions/{sid_a}/messages", json={"message": "Hijack"}, headers=hdr_b).status_code == 404
    assert client.post(f"/api/v1/text/sessions/{sid_a}/end", json={"reason": "HIJACK"}, headers=hdr_b).status_code == 404
    assert client.get(f"/api/v1/tools/{tc_unk}", headers=hdr_b).status_code == 404
    assert client.post(f"/api/v1/tools/{tc_unk}/approve", json={"expected_tool_name": "refund_customer"}, headers=hdr_b).status_code == 404
    assert client.post(f"/api/v1/tools/{tc_unk}/execute", headers=hdr_b).status_code == 404

    # UNKNOWN timeout preserves UNKNOWN and blocks retry
    assert client.post(f"/api/v1/tools/{tc_unk}/approve", json={"expected_tool_name": "refund_customer"}, headers=hdr_a_app).status_code == 200
    n8n_mode["state"] = "timeout"
    r_unk = client.post(f"/api/v1/tools/{tc_unk}/execute", headers=hdr_a)
    assert r_unk.status_code == 200 and r_unk.json()["status"] == "UNKNOWN"
    assert client.post(f"/api/v1/tools/{tc_unk}/execute", headers=hdr_a).status_code == 409

    # Expired approval cannot execute (410)
    tc_exp = _uid("tc-iso-exp")
    or_mode["tool_call_id"] = tc_exp
    assert client.post(f"/api/v1/text/sessions/{sid_a}/messages", json={"message": "Refund exp"}, headers=hdr_a).status_code == 200
    assert client.post(f"/api/v1/tools/{tc_exp}/approve", json={"expected_tool_name": "refund_customer"}, headers=hdr_a_app).status_code == 200
    with repo.tenant_context(tenant_a) as cur:
        cur.execute("UPDATE model_tool_executions SET approval_expires_at = %s WHERE tool_execution_id = %s;", (time.time() - 5, tc_exp))
    assert client.post(f"/api/v1/tools/{tc_exp}/execute", headers=hdr_a).status_code == 410

    # Revoked agent cannot start new session (403)
    cur_ver = client.get(f"/api/v1/agents/{ag_a}", headers=hdr_a).json()["agent"]["version"]
    assert client.post(f"/api/v1/agents/{ag_a}/revoke", json={"reason": "Decommissioned", "expected_version": cur_ver}, headers=hdr_a).status_code == 200
    assert client.post("/api/v1/text/sessions", json={"agent_id": ag_a}, headers=hdr_a).status_code == 403
