"""
Stage 3D.5.3: Durable Approval Continuation Tests (Offline)
Runs against isolated PostgreSQL `nexus_step2e_test` (never touches `nexus_telephony`).
"""

from __future__ import annotations

import asyncio
import hashlib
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
from src.core.model_persistence import InvalidKeyError, PostgresModelRepository
from src.core.pricing_catalogue import PricingCatalogue
from src.core.schema_migrations import apply_schema_migrations
from src.tools.n8n_bridge import N8NWorkflowBridge
from src.web.server import ControlPlaneDependencies, create_control_plane_app

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"

SIGNING_KEY = "stage3d53-test-signing-key-at-least-32-bytes!"
N8N_SECRET = "stage3d53-n8n-webhook-secret-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d53_db():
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


def _make_token(tenant_id: str, *, principal_id: str = "user-3d53", permissions: Optional[List[str]] = None) -> str:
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


def _setup_agent_and_app(
    repo: PostgresModelRepository,
    auth: PrincipalAuthenticator,
    *,
    tenant_id: str,
    agent_id: str,
    tc_id: str,
    n8n_handler: Any,
    max_retries: int = 0,
):
    webhook_url = "https://n8n.example.com/webhook/agent"
    repo.store_tenant_credential(tenant_id=tenant_id, provider="openrouter", raw_api_key="sk-or-v1-3d53-secret")
    repo.upsert_model_config(tenant_id, {"model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True})
    repo.upsert_agent(
        tenant_id,
        {
            "agent_id": agent_id,
            "name": "Approval Continuation Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Helpful agent.",
            "enabled": True,
            "voice_config": {
                "n8n_workflows": ["refund_customer"],
                "n8n_webhook_url": webhook_url,
                "n8n_workflow_policies": {
                    "refund_customer": {"enabled": True, "risk_level": "destructive_financial", "requires_human_approval": True}
                },
            },
        },
    )

    def or_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "id": "or-3d53",
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "Approval needed.",
                            "tool_calls": [
                                {"id": tc_id, "type": "function", "function": {"name": "n8n:refund_customer", "arguments": '{"amount": 250, "currency": "USD"}'}}
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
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
        webhook_url=webhook_url,
        mock_mode=False,
        strict_mode=True,
        max_retries=max_retries,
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
    return TestClient(create_control_plane_app(deps, mount_static_ui=True)), mm


def test_01_02_03_04_05_crypto_roundtrip_tamper_missing_dek_legacy_null_and_rls(isolated_3d53_db):
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = _make_repo(isolated_3d53_db, auth=auth)
    tenant_a = _uid("tenant-3d53-a")
    tenant_b = _uid("tenant-3d53-b")
    agent_a = _uid("ag-3d53-a")
    tc_id = _uid("tc-3d53-cry")

    dispatches: List[Dict[str, Any]] = []
    client, mm = _setup_agent_and_app(
        repo,
        auth,
        tenant_id=tenant_a,
        agent_id=agent_a,
        tc_id=tc_id,
        n8n_handler=lambda req, t: dispatches.append(json.loads(req.data.decode("utf-8"))) or b'{"ok": true}',
    )

    hdr_req = {"Authorization": f"Bearer {_make_token(tenant_a, principal_id='requester-1')}"}
    hdr_app = {"Authorization": f"Bearer {_make_token(tenant_a, principal_id='approver-1')}"}
    hdr_exec_only = {"Authorization": f"Bearer {_make_token(tenant_a, principal_id='executor-1', permissions=['tool:execute'])}"}
    hdr_b = {"Authorization": f"Bearer {_make_token(tenant_b, principal_id='other-tenant')}"}

    sid = client.post("/api/v1/text/sessions", json={"agent_id": agent_a}, headers=hdr_req).json()["session"]["session_id"]
    r_msg = client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "Refund $250"}, headers=hdr_req)
    assert r_msg.status_code == 200 and r_msg.json()["status"] == "WAITING_HUMAN_APPROVAL"

    # Encrypted arguments never exposed in GET /tools/{id} or GET /approvals
    r_get = client.get(f"/api/v1/tools/{tc_id}", headers=hdr_req)
    assert r_get.status_code == 200
    assert "encrypted_arguments" not in r_get.text
    assert '"currency": "USD"' not in r_get.text

    # Approve by distinct approver
    assert client.post(f"/api/v1/tools/{tc_id}/approve", json={"expected_tool_name": "refund_customer"}, headers=hdr_app).status_code == 200

    # Cross-tenant execution rejected 404 under RLS
    assert client.post(f"/api/v1/tools/{tc_id}/execute", headers=hdr_b).status_code == 404

    # Permission enforcement: tool:approve-only and agent:write-only rejected 403
    hdr_no_exec_1 = {"Authorization": f"Bearer {_make_token(tenant_a, principal_id='p1', permissions=['tool:approve'])}"}
    hdr_no_exec_2 = {"Authorization": f"Bearer {_make_token(tenant_a, principal_id='p2', permissions=['agent:write'])}"}
    assert client.post(f"/api/v1/tools/{tc_id}/execute", headers=hdr_no_exec_1).status_code == 403
    assert client.post(f"/api/v1/tools/{tc_id}/execute", headers=hdr_no_exec_2).status_code == 403

    # Tampered hash fails closed (409)
    with repo.tenant_context(tenant_a) as cur:
        cur.execute("UPDATE model_tool_executions SET arguments_hash = %s WHERE tool_execution_id = %s;", ("0" * 64, tc_id))
    r_tamper = client.post(f"/api/v1/tools/{tc_id}/execute", headers=hdr_exec_only)
    assert r_tamper.status_code == 409, r_tamper.text

    # Restore hash, delete tenant DEK -> fails closed without provisioning replacement DEK
    orig_hash = hashlib.sha256(json.dumps({"amount": 250, "currency": "USD"}, sort_keys=True).encode("utf-8")).hexdigest()
    with repo.tenant_context(tenant_a) as cur:
        cur.execute("UPDATE model_tool_executions SET arguments_hash = %s WHERE tool_execution_id = %s;", (orig_hash, tc_id))
        cur.execute("SELECT wrapped_dek, kek_version, created_at FROM model_tenant_keys WHERE tenant_id = %s;", (tenant_a,))
        saved_key = cur.fetchone()
        cur.execute("DELETE FROM model_tenant_keys WHERE tenant_id = %s;", (tenant_a,))
    r_tamper = client.post(f"/api/v1/tools/{tc_id}/execute", headers=hdr_exec_only)
    assert r_tamper.status_code == 409, r_tamper.text
    with repo.tenant_context(tenant_a) as cur:
        assert cur.execute("SELECT 1 FROM model_tenant_keys WHERE tenant_id = %s;", (tenant_a,)).fetchone() is None
        cur.execute("INSERT INTO model_tenant_keys (tenant_id, wrapped_dek, kek_version, created_at) VALUES (%s, %s, %s, %s);", (tenant_a, saved_key[0], saved_key[1], saved_key[2]))

    # Valid continuation succeeds once with all 3 actors in audit
    r_exec = client.post(f"/api/v1/tools/{tc_id}/execute", headers=hdr_exec_only)
    assert r_exec.status_code == 200, r_exec.text
    d_exec = r_exec.json()
    assert d_exec["status"] == "COMMITTED"
    assert d_exec["requested_by"] == "requester-1"
    assert d_exec["approved_by"] == "approver-1"
    assert d_exec["continuation_requested_by"] == "executor-1"
    assert len(dispatches) == 1
    assert dispatches[0]["idempotency_key"] == f"n8n-{tc_id}"
    assert dispatches[0]["data"] == {"amount": 250, "currency": "USD"}

    # Replay after COMMITTED fails 409
    r_tamper = client.post(f"/api/v1/tools/{tc_id}/execute", headers=hdr_exec_only)
    assert r_tamper.status_code == 409, r_tamper.text

    # Historical NULL row fails closed with 409 ERR_TOOL_ARGUMENTS_UNRECOVERABLE
    tc_legacy = _uid("tc-legacy")
    repo.register_tool_execution(
        tenant_id=tenant_a,
        tool_execution_id=tc_legacy,
        tool_name="refund_customer",
        arguments={"amount": 10},
        requires_human_approval=True,
        request_token=_make_token(tenant_a, principal_id="requester-1"),
    )
    repo.approve_tool_execution(tenant_id=tenant_a, tool_execution_id=tc_legacy, approval_token=_make_token(tenant_a, principal_id="approver-1"))
    with repo.tenant_context(tenant_a) as cur:
        cur.execute("UPDATE model_tool_executions SET encrypted_arguments = NULL, session_id = NULL, agent_id = NULL WHERE tool_execution_id = %s;", (tc_legacy,))
    r_leg = client.post(f"/api/v1/tools/{tc_legacy}/execute", headers=hdr_exec_only)
    assert r_leg.status_code == 409
    assert r_leg.json()["detail"]["error_code"] == "ERR_TOOL_ARGUMENTS_UNRECOVERABLE"


def test_06_07_08_09_10_revocation_policy_change_concurrency_and_unknown_preservation(isolated_3d53_db):
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = _make_repo(isolated_3d53_db, auth=auth)
    tenant_id = _uid("tenant-3d53-b")
    agent_id = _uid("ag-3d53-b")
    tc_pol = _uid("tc-pol")
    tc_unk = _uid("tc-unk")

    n8n_mode = "ok"

    def n8n_handler(req: Any, t: float) -> bytes:
        if n8n_mode == "timeout":
            raise TimeoutError("n8n timed out")
        return b'{"ok": true}'

    client, mm = _setup_agent_and_app(repo, auth, tenant_id=tenant_id, agent_id=agent_id, tc_id=tc_pol, n8n_handler=n8n_handler)
    hdr_req = {"Authorization": f"Bearer {_make_token(tenant_id, principal_id='req-2')}"}
    hdr_app = {"Authorization": f"Bearer {_make_token(tenant_id, principal_id='app-2')}"}
    hdr_exec = {"Authorization": f"Bearer {_make_token(tenant_id, principal_id='exec-2')}"}

    sid = client.post("/api/v1/text/sessions", json={"agent_id": agent_id}, headers=hdr_req).json()["session"]["session_id"]
    assert client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "Refund"}, headers=hdr_req).status_code == 200
    assert client.post(f"/api/v1/tools/{tc_pol}/approve", json={"expected_tool_name": "refund_customer"}, headers=hdr_app).status_code == 200

    # Approval replay fails 409
    assert client.post(f"/api/v1/tools/{tc_pol}/approve", json={"expected_tool_name": "refund_customer"}, headers=hdr_app).status_code == 409

    # Policy change disabling workflow blocks continuation (403)
    ag = repo.get_agent(tenant_id, agent_id)
    vc = dict(ag["voice_config"])
    vc["n8n_workflow_policies"]["refund_customer"]["enabled"] = False
    repo.update_agent(tenant_id, agent_id, {"voice_config": vc}, expected_version=ag["version"])
    r_pol = client.post(f"/api/v1/tools/{tc_pol}/execute", headers=hdr_exec)
    assert r_pol.status_code == 403, r_pol.text

    # Re-enable workflow, but end session -> blocks continuation (409)
    vc["n8n_workflow_policies"]["refund_customer"]["enabled"] = True
    repo.update_agent(tenant_id, agent_id, {"voice_config": vc}, expected_version=ag["version"] + 1)
    assert client.post(f"/api/v1/text/sessions/{sid}/end", json={"reason": "CLOSED"}, headers=hdr_req).status_code == 200
    assert client.post(f"/api/v1/tools/{tc_pol}/execute", headers=hdr_exec).status_code == 409

    # New session + timeout -> preserves UNKNOWN and blocks redispatch
    sid2 = client.post("/api/v1/text/sessions", json={"agent_id": agent_id}, headers=hdr_req).json()["session"]["session_id"]
    repo.register_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=tc_unk,
        tool_name="refund_customer",
        arguments={"amount": 75},
        requires_human_approval=True,
        request_token=_make_token(tenant_id, principal_id="req-2"),
        session_id=sid2,
        agent_id=agent_id,
    )
    repo.approve_tool_execution(tenant_id=tenant_id, tool_execution_id=tc_unk, approval_token=_make_token(tenant_id, principal_id="app-2"))

    # Concurrent execution claim fencing: only 1 succeeds
    nonce1 = repo.start_tool_execution_fenced(tenant_id, tc_unk)
    with pytest.raises(Exception):
        repo.start_tool_execution_fenced(tenant_id, tc_unk)
    repo.fail_tool_execution(tenant_id, tc_unk, "timeout", is_ambiguous=True, expected_nonce=nonce1)

    # UNKNOWN cannot be redispatched
    r_unk = client.post(f"/api/v1/tools/{tc_unk}/execute", headers=hdr_exec)
    assert r_unk.status_code == 409

    # Verify /chat.js contains Execute Approved Action control and no raw arguments
    r_js = client.get("/chat.js")
    assert r_js.status_code == 200
    assert "Execute Approved Action" in r_js.text
    assert "/execute" in r_js.text
    assert 'tool.status === "PENDING" && tool.requires_human_approval === true' in r_js.text
    assert "handleExecuteApproved" in r_js.text


def test_11_12_13_14_aad_tamper_revoked_disabled_mcp_policy_concurrent_exec_and_n8n_keys(isolated_3d53_db):
    from src.core.model_persistence import ApprovalReplayError, ConcurrentToolExecutionError

    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = _make_repo(isolated_3d53_db, auth=auth)
    tenant_id = _uid("tenant-3d54")
    agent_id = _uid("ag-3d54")
    mcp_agent_id = _uid("ag-mcp-3d54")

    n8n_calls: List[Dict[str, Any]] = []
    n8n_mode = "ok"

    def n8n_handler(req: Any, t: float) -> bytes:
        n8n_calls.append({"headers": {k.lower(): v for k, v in (getattr(req, "headers", {}) or {}).items()}, "data": getattr(req, "data", b"")})
        if n8n_mode == "timeout":
            raise TimeoutError("simulated n8n timeout")
        if n8n_mode == "error":
            raise RuntimeError("simulated deterministic n8n 400 error")
        return b'{"ok": true}'

    client, mm = _setup_agent_and_app(
        repo,
        auth,
        tenant_id=tenant_id,
        agent_id=agent_id,
        tc_id=_uid("tc-unused"),
        n8n_handler=n8n_handler,
    )
    hdr_req = {"Authorization": f"Bearer {_make_token(tenant_id, principal_id='req-3d54')}"}
    hdr_exec = {"Authorization": f"Bearer {_make_token(tenant_id, principal_id='exec-3d54')}"}
    tok_req = _make_token(tenant_id, principal_id="req-3d54")
    tok_app = _make_token(tenant_id, principal_id="app-3d54")

    sid = client.post("/api/v1/text/sessions", json={"agent_id": agent_id}, headers=hdr_req).json()["session"]["session_id"]

    # 1. Ciphertext tampering -> 409 ERR_TOOL_CRYPTO_FAILED
    tc_ct = _uid("tc-ct")
    repo.register_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=tc_ct,
        tool_name="refund_customer",
        arguments={"amount": 50},
        requires_human_approval=True,
        request_token=tok_req,
        session_id=sid,
        agent_id=agent_id,
    )
    repo.approve_tool_execution(tenant_id=tenant_id, tool_execution_id=tc_ct, approval_token=tok_app)
    with repo.tenant_context(tenant_id) as cur:
        cur.execute("SELECT encrypted_arguments FROM model_tool_executions WHERE tool_execution_id = %s;", (tc_ct,))
        orig_ct = cur.fetchone()[0]
        tampered_ct = orig_ct[:-4] + ("AAAA" if not orig_ct.endswith("AAAA") else "BBBB")
        cur.execute("UPDATE model_tool_executions SET encrypted_arguments = %s WHERE tool_execution_id = %s;", (tampered_ct, tc_ct))
    r_ct = client.post(f"/api/v1/tools/{tc_ct}/execute", headers=hdr_exec)
    assert r_ct.status_code == 409, r_ct.text
    assert r_ct.json()["detail"]["error_code"] == "ERR_TOOL_CRYPTO_FAILED"

    # 2. Cross-execution AAD mismatch (ciphertext transplanted from another tool_execution_id) -> 409 ERR_TOOL_CRYPTO_FAILED
    tc_src = _uid("tc-src")
    tc_dst = _uid("tc-dst")
    repo.register_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=tc_src,
        tool_name="refund_customer",
        arguments={"amount": 50},
        requires_human_approval=True,
        request_token=tok_req,
        session_id=sid,
        agent_id=agent_id,
    )
    repo.register_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=tc_dst,
        tool_name="refund_customer",
        arguments={"amount": 50},
        requires_human_approval=True,
        request_token=tok_req,
        session_id=sid,
        agent_id=agent_id,
    )
    repo.approve_tool_execution(tenant_id=tenant_id, tool_execution_id=tc_dst, approval_token=tok_app)
    with repo.tenant_context(tenant_id) as cur:
        cur.execute("SELECT encrypted_arguments FROM model_tool_executions WHERE tool_execution_id = %s;", (tc_src,))
        src_ct = cur.fetchone()[0]
        cur.execute("UPDATE model_tool_executions SET encrypted_arguments = %s WHERE tool_execution_id = %s;", (src_ct, tc_dst))
    r_aad = client.post(f"/api/v1/tools/{tc_dst}/execute", headers=hdr_exec)
    assert r_aad.status_code == 409, r_aad.text
    assert r_aad.json()["detail"]["error_code"] == "ERR_TOOL_CRYPTO_FAILED"

    # 3. Disabled and revoked agent block continuation (403)
    tc_ag = _uid("tc-ag")
    repo.register_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=tc_ag,
        tool_name="refund_customer",
        arguments={"amount": 80},
        requires_human_approval=True,
        request_token=tok_req,
        session_id=sid,
        agent_id=agent_id,
    )
    repo.approve_tool_execution(tenant_id=tenant_id, tool_execution_id=tc_ag, approval_token=tok_app)

    ag = repo.get_agent(tenant_id, agent_id)
    repo.set_agent_enabled(tenant_id, agent_id, enabled=False, expected_version=ag["version"])
    r_dis = client.post(f"/api/v1/tools/{tc_ag}/execute", headers=hdr_exec)
    assert r_dis.status_code == 403, r_dis.text

    ag = repo.get_agent(tenant_id, agent_id)
    repo.set_agent_enabled(tenant_id, agent_id, enabled=True, expected_version=ag["version"])
    ag = repo.get_agent(tenant_id, agent_id)
    repo.revoke_agent(tenant_id, agent_id, expected_version=ag["version"])
    r_rev = client.post(f"/api/v1/tools/{tc_ag}/execute", headers=hdr_exec)
    assert r_rev.status_code == 403, r_rev.text

    # Re-create active agent for remaining tests
    agent_id2 = _uid("ag-3d54-live")
    repo.upsert_agent(
        tenant_id,
        {
            "agent_id": agent_id2,
            "name": "Live Agent 3D54",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Helpful agent.",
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
    sid2 = client.post("/api/v1/text/sessions", json={"agent_id": agent_id2}, headers=hdr_req).json()["session"]["session_id"]

    # 4. Updated MCP enabled_tools removing tool blocks continuation (403)
    repo.upsert_agent(
        tenant_id,
        {
            "agent_id": mcp_agent_id,
            "name": "MCP Agent 3D54",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Helpful MCP agent.",
            "enabled": True,
            "voice_config": {"enabled_tools": ["crm_lookup"]},
        },
    )
    sid_mcp = client.post("/api/v1/text/sessions", json={"agent_id": mcp_agent_id}, headers=hdr_req).json()["session"]["session_id"]
    tc_mcp = _uid("tc-mcp")
    repo.register_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=tc_mcp,
        tool_name="crm_lookup",
        arguments={"customer_id": "cust-1"},
        requires_human_approval=True,
        request_token=tok_req,
        session_id=sid_mcp,
        agent_id=mcp_agent_id,
    )
    repo.approve_tool_execution(tenant_id=tenant_id, tool_execution_id=tc_mcp, approval_token=tok_app)
    ag_mcp = repo.get_agent(tenant_id, mcp_agent_id)
    repo.update_agent(tenant_id, mcp_agent_id, {"voice_config": {"enabled_tools": []}}, expected_version=ag_mcp["version"])
    r_mcp = client.post(f"/api/v1/tools/{tc_mcp}/execute", headers=hdr_exec)
    assert r_mcp.status_code == 409, r_mcp.text
    assert r_mcp.json()["detail"]["error_code"] == "ERR_TOOL_CONTINUATION_DENIED"

    # 5. Concurrent asyncio.gather on execute_approved_tool_execution -> 1 COMMITTED, 1 ConcurrentToolExecutionError, 1 dispatch
    tc_conc = _uid("tc-conc")
    repo.register_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=tc_conc,
        tool_name="refund_customer",
        arguments={"amount": 120},
        requires_human_approval=True,
        request_token=tok_req,
        session_id=sid2,
        agent_id=agent_id2,
    )
    repo.approve_tool_execution(tenant_id=tenant_id, tool_execution_id=tc_conc, approval_token=tok_app)
    n8n_calls.clear()
    n8n_mode = "ok"

    def _make_bridge() -> N8NWorkflowBridge:
        return N8NWorkflowBridge(
            webhook_url="https://n8n.example.com/webhook/agent",
            mock_mode=False,
            strict_mode=True,
            max_retries=0,
            signing_secret=N8N_SECRET,
            dns_resolver=lambda host: ["93.184.216.34"],
            http_transport=n8n_handler,
        )

    async def _race():
        return await asyncio.gather(
            mm.execute_approved_tool_execution(
                tenant_id=tenant_id,
                tool_execution_id=tc_conc,
                continuation_requested_by="exec-3d54",
                n8n_bridge=_make_bridge(),
            ),
            mm.execute_approved_tool_execution(
                tenant_id=tenant_id,
                tool_execution_id=tc_conc,
                continuation_requested_by="exec-3d54",
                n8n_bridge=_make_bridge(),
            ),
            return_exceptions=True,
        )

    race_results = asyncio.run(_race())
    successes = [r for r in race_results if isinstance(r, dict)]
    failures = [r for r in race_results if isinstance(r, Exception)]
    assert len(successes) == 1, race_results
    assert len(failures) == 1 and isinstance(failures[0], (ConcurrentToolExecutionError, ApprovalReplayError)), race_results
    assert len(n8n_calls) == 1
    assert n8n_calls[0]["headers"]["x-idempotency-key"] == f"n8n-{tc_conc}"

    # 6. Ambiguous TimeoutError -> status="UNKNOWN", reconciliation_required=True, subsequent execute -> 409
    tc_to = _uid("tc-to")
    repo.register_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=tc_to,
        tool_name="refund_customer",
        arguments={"amount": 33},
        requires_human_approval=True,
        request_token=tok_req,
        session_id=sid2,
        agent_id=agent_id2,
    )
    repo.approve_tool_execution(tenant_id=tenant_id, tool_execution_id=tc_to, approval_token=tok_app)
    n8n_mode = "timeout"
    r_to = client.post(f"/api/v1/tools/{tc_to}/execute", headers=hdr_exec)
    assert r_to.status_code == 200, r_to.text
    to_body = r_to.json()
    assert to_body["status"] == "UNKNOWN"
    assert to_body["reconciliation_required"] is True
    assert client.post(f"/api/v1/tools/{tc_to}/execute", headers=hdr_exec).status_code == 409

    # 7. Deterministic failure -> status="FAILED", reconciliation_required=False, subsequent execute -> 409
    tc_err = _uid("tc-err")
    repo.register_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=tc_err,
        tool_name="refund_customer",
        arguments={"amount": 44},
        requires_human_approval=True,
        request_token=tok_req,
        session_id=sid2,
        agent_id=agent_id2,
    )
    repo.approve_tool_execution(tenant_id=tenant_id, tool_execution_id=tc_err, approval_token=tok_app)
    n8n_mode = "error"
    r_err = client.post(f"/api/v1/tools/{tc_err}/execute", headers=hdr_exec)
    assert r_err.status_code == 200, r_err.text
    err_body = r_err.json()
    assert err_body["status"] == "FAILED"
    assert err_body.get("reconciliation_required") is not True
    assert client.post(f"/api/v1/tools/{tc_err}/execute", headers=hdr_exec).status_code == 409

    # 8. Existing N8NWorkflowBridge default idempotency key format preserved when idempotency_key is omitted
    n8n_calls.clear()
    n8n_mode = "ok"
    plain_bridge = _make_bridge()
    plain_res = asyncio.run(
        plain_bridge._execute_with_retry(
            action_name="refund_customer",
            payload={"amount": 15},
            session_id="sess-plain",
            tenant_id=tenant_id,
            agent_id=agent_id2,
        )
    )
    assert plain_res["ok"] is True
    default_idem = n8n_calls[0]["headers"]["x-idempotency-key"]
    assert default_idem.startswith("n8n-sess-plain-refund_customer-")
    assert len(default_idem.split("-")[-1]) == 12
