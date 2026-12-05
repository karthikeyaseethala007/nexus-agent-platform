"""
Stage 3D.13: Text Platform Security & Adversarial Testing (Offline)
Runs against isolated PostgreSQL `nexus_step2e_test` (never touches `nexus_telephony`).
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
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
from src.tools.n8n_bridge import N8NWebhookSecurityError, _NoRedirectHandler, validate_n8n_webhook_url
from src.web.server import ControlPlaneDependencies, create_control_plane_app

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"

SIGNING_KEY = "stage3d13-test-signing-key-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d13_db():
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
    principal_id: str = "user-3d13",
    permissions: Optional[List[str]] = None,
    iss: str = DEFAULT_ISSUER,
    aud: str = DEFAULT_AUDIENCE,
    exp_offset: int = 600,
    key: str = SIGNING_KEY,
) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": principal_id,
            "tenant_id": tenant_id,
            "permissions": permissions
            if permissions is not None
            else ["agent:read", "agent:write", "model:read", "tool:read", "tool:execute", "tool:approve", "usage:read"],
            "iat": now,
            "exp": now + exp_offset,
            "jti": uuid.uuid4().hex,
            "iss": iss,
            "aud": aud,
        },
        key,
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
    mm = ModelManager(
        persistence=repo,
        pricing_catalogue=PricingCatalogue(),
        execution_mode=ExecutionMode.LIVE_ONLY,
        require_persistence=True,
        allow_direct_provider_fallback=False,
        register_default_openrouter=True,
    )
    mm.register_adapter(
        ProviderType.OPENROUTER,
        OpenRouterAdapter(http_transport=httpx.MockTransport(lambda req: httpx.Response(200, json={}))),
    )
    deps = ControlPlaneDependencies(
        authenticator=auth,
        model_repo=repo,
        control_store=repo,
        model_manager=mm,
        strict_mode=True,
        require_livekit_dispatch=False,
    )
    return TestClient(create_control_plane_app(deps, mount_static_ui=True)), repo


def test_01_auth_spoofing_bounds_and_privilege_escalation(isolated_3d13_db):
    client, repo = _build_app(isolated_3d13_db)
    tenant_a = _uid("tenant-adv-a")
    tenant_b = _uid("tenant-adv-b")
    repo.store_tenant_credential(tenant_id=tenant_a, provider="openrouter", raw_api_key="sk-or-v1-adv-a")
    repo.upsert_model_config(tenant_a, {"model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True})

    # 1. Invalid JWTs (missing, malformed, expired, bad iss, bad aud, bad sig)
    assert client.get("/api/v1/agents").status_code == 401
    assert client.get("/api/v1/agents", headers={"Authorization": "Bearer not-a-jwt"}).status_code == 401
    assert client.get("/api/v1/agents", headers={"Authorization": f"Bearer {_make_token(tenant_a, exp_offset=-5)}"}).status_code == 401
    assert client.get("/api/v1/agents", headers={"Authorization": f"Bearer {_make_token(tenant_a, iss='evil-iss')}"}).status_code == 401
    assert client.get("/api/v1/agents", headers={"Authorization": f"Bearer {_make_token(tenant_a, aud='evil-aud')}"}).status_code == 401
    assert client.get("/api/v1/agents", headers={"Authorization": f"Bearer {_make_token(tenant_a, key='wrong-signing-key-at-least-32-bytes!')}"}).status_code == 401

    # 2. Permission boundaries & privilege escalation
    hdr_read = {"Authorization": f"Bearer {_make_token(tenant_a, permissions=['agent:read'])}"}
    assert client.post("/api/v1/agents", json={"agent_id": "x", "name": "x", "model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT"}, headers=hdr_read).status_code == 403

    hdr_approve_only = {"Authorization": f"Bearer {_make_token(tenant_a, principal_id='app-adv', permissions=['tool:approve'])}"}
    hdr_exec_only = {"Authorization": f"Bearer {_make_token(tenant_a, principal_id='exec-adv', permissions=['tool:execute'])}"}
    assert client.post("/api/v1/tools/tc-fake/execute", headers=hdr_approve_only).status_code == 403
    assert client.post("/api/v1/tools/tc-fake/approve", json={"expected_tool_name": "refund_customer"}, headers=hdr_exec_only).status_code == 403

    # 3. Principal spoofing & extra fields rejected (422), cross-tenant spoofing rejected (403)
    hdr_a = {"Authorization": f"Bearer {_make_token(tenant_a, principal_id='user-a')}"}
    assert client.post("/api/v1/tools/tc-fake/approve", json={"expected_tool_name": "x", "approver_id": "spoofed"}, headers=hdr_a).status_code == 422
    assert client.get(f"/api/v1/text/sessions?tenant_id={tenant_b}", headers=hdr_a).status_code == 403

    # 4. Pagination & message size bounds
    assert client.get("/api/v1/text/sessions?limit=10000", headers=hdr_a).status_code == 422
    assert client.get("/api/v1/text/sessions?offset=-1", headers=hdr_a).status_code == 422

    ag_a = _uid("ag-adv")
    repo.upsert_agent(
        tenant_a,
        {
            "agent_id": ag_a,
            "name": "Adv Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Safe.",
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
    sid_a = client.post("/api/v1/text/sessions", json={"agent_id": ag_a}, headers=hdr_a).json()["session"]["session_id"]
    assert client.post(f"/api/v1/text/sessions/{sid_a}/messages", json={"message": "A" * 40000}, headers=hdr_a).status_code == 422

    # 5. Policy weakening rejected (400)
    v = client.get(f"/api/v1/agents/{ag_a}", headers=hdr_a).json()["agent"]["version"]
    r_weak = client.patch(
        f"/api/v1/agents/{ag_a}",
        json={
            "expected_version": v,
            "voice_config": {
                "n8n_workflows": ["refund_customer"],
                "n8n_webhook_url": "https://n8n.example.com/webhook/agent",
                "n8n_workflow_policies": {
                    "refund_customer": {"enabled": True, "risk_level": "low", "requires_human_approval": False}
                },
            },
        },
        headers=hdr_a,
    )
    assert r_weak.status_code == 400


def test_02_crypto_substitution_info_disclosure_and_ssrf_boundaries(isolated_3d13_db):
    client, repo = _build_app(isolated_3d13_db)
    tenant_a = _uid("tenant-crypt-a")
    tenant_b = _uid("tenant-crypt-b")
    for tid in (tenant_a, tenant_b):
        repo.store_tenant_credential(tenant_id=tid, provider="openrouter", raw_api_key=f"sk-or-v1-{tid}")

    hdr_a_req = {"Authorization": f"Bearer {_make_token(tenant_a, principal_id='req-a')}"}
    hdr_a_app = {"Authorization": f"Bearer {_make_token(tenant_a, principal_id='app-a')}"}
    hdr_b_app = {"Authorization": f"Bearer {_make_token(tenant_b, principal_id='app-b')}"}

    # Cross-tenant ciphertext transplant fails with 409 ERR_TOOL_CRYPTO_FAILED
    tc_a = _uid("tc-adv-a")
    tc_b = _uid("tc-adv-b")
    repo.register_tool_execution(
        tenant_id=tenant_a,
        tool_execution_id=tc_a,
        tool_name="refund_customer",
        arguments={"amount": 10},
        requires_human_approval=True,
        request_token=_make_token(tenant_a, principal_id="req-a"),
        session_id="sess-a",
        agent_id="ag-a",
    )
    repo.register_tool_execution(
        tenant_id=tenant_b,
        tool_execution_id=tc_b,
        tool_name="refund_customer",
        arguments={"amount": 10},
        requires_human_approval=True,
        request_token=_make_token(tenant_b, principal_id="req-b"),
        session_id="sess-b",
        agent_id="ag-b",
    )
    repo.approve_tool_execution(tenant_id=tenant_a, tool_execution_id=tc_a, approval_token=_make_token(tenant_a, principal_id="app-a"))
    with repo.tenant_context(tenant_b) as cur:
        cur.execute("SELECT encrypted_arguments FROM model_tool_executions WHERE tool_execution_id = %s;", (tc_b,))
        ct_b = cur.fetchone()[0]
    with repo.tenant_context(tenant_a) as cur:
        cur.execute("UPDATE model_tool_executions SET encrypted_arguments = %s WHERE tool_execution_id = %s;", (ct_b, tc_a))

    r_xct = client.post(f"/api/v1/tools/{tc_a}/execute", headers=hdr_a_req)
    assert r_xct.status_code == 409
    assert r_xct.json()["detail"]["error_code"] == "ERR_TOOL_CRYPTO_FAILED"

    # Info disclosure: GET /api/v1/tools/{id} must not expose encrypted_arguments or execution_nonce
    r_info = client.get(f"/api/v1/tools/{tc_a}", headers=hdr_a_req)
    assert r_info.status_code == 200
    body_str = str(r_info.json())
    assert "encrypted_arguments" not in body_str
    assert "execution_nonce" not in body_str
    assert client.get(f"/api/v1/tools/{tc_a}", headers=hdr_b_app).status_code == 404

    # SSRF adversarial URLs (including IPv4-mapped IPv6 IMDS & loopback)
    blocked_urls = [
        ("http://127.0.0.1/hook", False, True),
        ("http://[::1]/hook", False, True),
        ("https://169.254.169.254/latest/meta-data", True, False),
        ("https://[::ffff:169.254.169.254]/latest/meta-data", True, False),  # IPv4-mapped IPv6 IMDS even with allow_private_network=True!
        ("http://[::ffff:127.0.0.1]/hook", False, True),  # IPv4-mapped IPv6 loopback in strict HTTPS mode
        ("https://10.0.0.5/hook", False, False),
        ("https://[fe80::1]/hook", True, False),
        ("https://metadata.internal/hook", False, False),
        ("file:///etc/passwd", True, False),
    ]
    for url, allow_priv, req_https in blocked_urls:
        with pytest.raises(N8NWebhookSecurityError):
            validate_n8n_webhook_url(url, allow_private_network=allow_priv, require_https=req_https)

    # DNS resolution to IMDS blocked
    with pytest.raises(N8NWebhookSecurityError):
        validate_n8n_webhook_url(
            "https://rebind.example.com/hook",
            require_https=True,
            dns_resolver=lambda h: ["169.254.169.254"],
        )

    # HTTP redirect to IMDS blocked by _NoRedirectHandler
    handler = _NoRedirectHandler()
    req = urllib.request.Request("https://n8n.example.com/hook")
    with pytest.raises(N8NWebhookSecurityError):
        handler.redirect_request(req, None, 302, "Found", {}, "http://169.254.169.254/latest/meta-data")
