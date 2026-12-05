"""
Stage 3D.4: Text-Agent Conversation Management UI & API Tests (Offline)
Runs against isolated PostgreSQL `nexus_step2e_test` (never touches `nexus_telephony`).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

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

SIGNING_KEY = "stage3d4-test-signing-key-at-least-32-bytes!"
N8N_SECRET = "stage3d4-n8n-webhook-secret-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d4_db():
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


def _make_token(tenant_id: str, *, principal_id: str = "chat-user-3d4", exp_offset: int = 600) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": principal_id,
            "tenant_id": tenant_id,
            "permissions": [
                "agent:read",
                "agent:write",
                "model:read",
                "tool:read",
                "tool:execute",
                "tool:approve",
                "tool:reject",
            ],
            "iat": now,
            "exp": now + exp_offset,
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


def test_01_static_chat_assets_security_and_isolation(isolated_3d4_db):
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = _make_repo(isolated_3d4_db, auth=auth)
    deps = ControlPlaneDependencies(
        authenticator=auth,
        model_repo=repo,
        control_store=repo,
        strict_mode=True,
        require_livekit_dispatch=False,
    )
    client = TestClient(create_control_plane_app(deps, mount_static_ui=True))

    r_html = client.get("/chat")
    assert r_html.status_code == 200
    assert "Text-Agent Conversations" in r_html.text

    assert client.get("/chat.css").status_code == 200
    r_js = client.get("/chat.js")
    assert r_js.status_code == 200
    assert "innerHTML" not in r_js.text
    assert "localStorage" not in r_js.text
    assert "sk-or-" not in r_js.text

    if shutil.which("node"):
        js_path = VOICE_AGENT_DIR / "src" / "web" / "static" / "chat.js"
        chk = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True)
        assert chk.returncode == 0, chk.stderr

    # /agents and / (voice demo) remain intact
    assert client.get("/agents").status_code == 200
    assert "AI Voice Agent" in client.get("/").text


def test_02_conversation_retry_approval_unknown_and_termination_workflow(isolated_3d4_db):
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = _make_repo(isolated_3d4_db, auth=auth)
    tenant_a = _uid("tenant-3d4-a")
    tenant_b = _uid("tenant-3d4-b")
    agent_id = _uid("agent-3d4")
    webhook_url = "https://n8n.example.com/webhook/agent"

    repo.store_tenant_credential(tenant_id=tenant_a, provider="openrouter", raw_api_key="sk-or-v1-3d4-secret")
    repo.upsert_model_config(tenant_a, {"model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True})
    repo.upsert_agent(
        tenant_a,
        {
            "agent_id": agent_id,
            "name": "Chat Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Helpful chat agent.",
            "enabled": True,
            "voice_config": {
                "n8n_workflows": ["notify_crm", "refund_customer"],
                "n8n_webhook_url": webhook_url,
                "n8n_workflow_policies": {
                    "notify_crm": {"enabled": True, "risk_level": "low", "requires_human_approval": False},
                    "refund_customer": {"enabled": True, "risk_level": "destructive_financial", "requires_human_approval": True},
                },
            },
        },
    )

    n8n_mode = "timeout"

    def fake_n8n(req: Any, timeout: float) -> bytes:
        if n8n_mode == "timeout":
            raise TimeoutError("n8n timed out")
        return b'{"ok": true}'

    n8n_bridge = N8NWorkflowBridge(
        webhook_url=webhook_url,
        mock_mode=False,
        strict_mode=True,
        max_retries=0,
        signing_secret=N8N_SECRET,
        dns_resolver=lambda host: ["93.184.216.34"],
        http_transport=fake_n8n,
    )

    step = 0
    tc_app_id = _uid("tc-3d4-app")
    tc_unk_id = _uid("tc-3d4-unk")

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal step
        step += 1
        body = json.loads(request.content.decode("utf-8"))
        last_user = [m["content"] for m in body["messages"] if m["role"] == "user"][-1]
        if "fail-once" in last_user and step == 1:
            return httpx.Response(503, json={"error": {"message": "transient 503"}})
        if "refund" in last_user.lower():
            return httpx.Response(
                200,
                json={
                    "id": "or-app",
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": "Needs approval.",
                                "tool_calls": [{"id": tc_app_id, "type": "function", "function": {"name": "n8n:refund_customer", "arguments": '{"amount": 42}'}}],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
                },
            )
        if "timeout-tool" in last_user:
            return httpx.Response(
                200,
                json={
                    "id": "or-unk",
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [{"id": tc_unk_id, "type": "function", "function": {"name": "n8n:notify_crm", "arguments": "{}"}}],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
                },
            )
        return httpx.Response(
            200,
            json={
                "id": f"or-{step}",
                "model": body["model"],
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": f"Echo: {last_user}"}}],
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
    mm.register_adapter(ProviderType.OPENROUTER, OpenRouterAdapter(http_transport=httpx.MockTransport(handler)))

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

    tok_a = _make_token(tenant_a, principal_id="user-a")
    tok_reviewer = _make_token(tenant_a, principal_id="reviewer-a")
    tok_b = _make_token(tenant_b, principal_id="user-b")
    tok_exp = _make_token(tenant_a, exp_offset=-60)
    hdr_a = {"Authorization": f"Bearer {tok_a}"}
    hdr_rev = {"Authorization": f"Bearer {tok_reviewer}"}
    hdr_b = {"Authorization": f"Bearer {tok_b}"}

    # Expired auth rejected
    assert client.post("/api/v1/text/sessions", json={"agent_id": agent_id}, headers={"Authorization": f"Bearer {tok_exp}"}).status_code == 401

    # Start session
    sid = client.post("/api/v1/text/sessions", json={"agent_id": agent_id}, headers=hdr_a).json()["session"]["session_id"]

    # Transient 503 then idempotent retry with same idempotency_key
    r_502 = client.post(
        f"/api/v1/text/sessions/{sid}/messages",
        json={"message": "fail-once <script>xss</script>", "idempotency_key": "k-retry"},
        headers=hdr_a,
    )
    assert r_502.status_code == 502
    r_ok = client.post(
        f"/api/v1/text/sessions/{sid}/messages",
        json={"message": "fail-once <script>xss</script>", "idempotency_key": "k-retry"},
        headers=hdr_a,
    )
    assert r_ok.status_code == 200 and "<script>xss</script>" in r_ok.json()["reply"]

    # Duplicate submission returns deduplicated=True
    r_dup = client.post(
        f"/api/v1/text/sessions/{sid}/messages",
        json={"message": "fail-once <script>xss</script>", "idempotency_key": "k-retry"},
        headers=hdr_a,
    )
    assert r_dup.status_code == 200 and r_dup.json().get("deduplicated") is True

    # Approval workflow: user-a cannot self-approve (403), reviewer-a approves (200)
    r_app_turn = client.post(
        f"/api/v1/text/sessions/{sid}/messages",
        json={"message": "Please refund $42", "idempotency_key": "k-app"},
        headers=hdr_a,
    )
    assert r_app_turn.status_code == 200 and r_app_turn.json()["status"] == "WAITING_HUMAN_APPROVAL"
    assert client.post(f"/api/v1/tools/{tc_app_id}/approve", json={"expected_tool_name": "refund_customer"}, headers=hdr_a).status_code in (401, 403)
    assert client.post(f"/api/v1/tools/{tc_app_id}/approve", json={"expected_tool_name": "refund_customer"}, headers=hdr_rev).status_code == 200
    exec_after = client.get(f"/api/v1/tools/{tc_app_id}", headers=hdr_a).json()["execution"]
    assert exec_after["status"] == "PENDING"
    assert exec_after["approved_by"] == "reviewer-a"

    # UNKNOWN tool outcome
    r_unk = client.post(
        f"/api/v1/text/sessions/{sid}/messages",
        json={"message": "timeout-tool", "idempotency_key": "k-unk"},
        headers=hdr_a,
    )
    assert r_unk.status_code == 200 and r_unk.json()["status"] == "UNKNOWN_RECONCILIATION_REQUIRED"

    # Cross-tenant session access rejected
    assert client.get(f"/api/v1/text/sessions/{sid}/history", headers=hdr_b).status_code == 404
    assert client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "hi"}, headers=hdr_b).status_code == 404

    # Ordered history & termination
    hist = client.get(f"/api/v1/text/sessions/{sid}/history", headers=hdr_a).json()
    seqs = [t["seq_no"] for t in hist["turns"]]
    assert seqs == sorted(seqs)
    assert client.post(f"/api/v1/text/sessions/{sid}/end", json={"reason": "DONE"}, headers=hdr_a).status_code == 200
    assert client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "after end"}, headers=hdr_a).status_code == 409
