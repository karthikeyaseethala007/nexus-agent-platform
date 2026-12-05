"""
Stage 3D.12: Text Platform Resilience & Failure Recovery Tests (Offline)
Runs against isolated PostgreSQL `nexus_step2e_test` (never touches `nexus_telephony`).
"""

from __future__ import annotations

import asyncio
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
from src.core.model_manager import ExecutionMode, ModelManager, ProviderTimeoutError, ProviderType
from src.core.model_persistence import InvalidStateTransitionError, PostgresModelRepository, SessionOwnershipError
from src.core.pricing_catalogue import PricingCatalogue
from src.core.schema_migrations import apply_schema_migrations
from src.core.text_agent import TextAgentError, execute_text_agent_turn
from src.tools.n8n_bridge import N8NWorkflowBridge
from src.web.server import ControlPlaneDependencies, create_control_plane_app

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"

SIGNING_KEY = "stage3d12-test-signing-key-at-least-32-bytes!"
N8N_SECRET = "stage3d12-n8n-webhook-secret-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d12_db():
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


def _make_token(tenant_id: str, *, principal_id: str = "user-3d12", permissions: Optional[List[str]] = None) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": principal_id,
            "tenant_id": tenant_id,
            "permissions": permissions
            if permissions is not None
            else ["agent:read", "agent:write", "model:read", "tool:read", "tool:execute", "tool:approve", "usage:read"],
            "iat": now,
            "exp": now + 600,
            "jti": uuid.uuid4().hex,
            "iss": DEFAULT_ISSUER,
            "aud": DEFAULT_AUDIENCE,
        },
        SIGNING_KEY,
        algorithm="HS256",
    )


def _setup_env(db_urls: Dict[str, str]):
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
    or_calls = {"count": 0, "mode": "ok"}

    def or_handler(req: httpx.Request) -> httpx.Response:
        or_calls["count"] += 1
        body = json.loads(req.content.decode("utf-8"))
        if or_calls["mode"] == "timeout":
            raise httpx.ReadTimeout("simulated provider timeout")
        return httpx.Response(
            200,
            json={
                "id": "or-3d12",
                "model": body["model"],
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "Recovered reply"}}],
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
    n8n_calls = {"count": 0, "mode": "ok"}

    def n8n_handler(req: Any, t: float) -> bytes:
        n8n_calls["count"] += 1
        if n8n_calls["mode"] == "cancel":
            raise asyncio.CancelledError("client cancelled")
        if n8n_calls["mode"] == "timeout":
            raise TimeoutError("n8n timeout")
        return b'{"ok": true}'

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
    return TestClient(create_control_plane_app(deps, mount_static_ui=True)), repo, mm, n8n_bridge, or_calls, n8n_calls


def test_01_interrupted_turns_db_failure_and_recovery(isolated_3d12_db):
    client, repo, mm, _, or_calls, _ = _setup_env(isolated_3d12_db)
    tenant = _uid("tenant-3d12-turn")
    repo.store_tenant_credential(tenant_id=tenant, provider="openrouter", raw_api_key="sk-or-v1-3d12-turn")
    repo.upsert_model_config(tenant, {"model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True})
    ag = _uid("ag-3d12-turn")
    repo.upsert_agent(
        tenant,
        {
            "agent_id": ag,
            "name": "Resilience Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Helpful.",
            "enabled": True,
        },
    )
    tok = _make_token(tenant)
    hdr = {"Authorization": f"Bearer {tok}"}
    sid = client.post("/api/v1/text/sessions", json={"agent_id": ag}, headers=hdr).json()["session"]["session_id"]

    # 1. Ambiguous provider timeout -> fails closed (504), single provider call (no silent retry), lock released
    or_calls["count"] = 0
    or_calls["mode"] = "timeout"
    r_to = client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "Timeout test"}, headers=hdr)
    assert r_to.status_code == 504
    assert or_calls["count"] == 1
    hist_to = client.get(f"/api/v1/text/sessions/{sid}/history", headers=hdr).json()["turns"]
    assert all(t["role"] != "assistant" for t in hist_to)

    # 2. Subsequent valid request succeeds (lock was released)
    or_calls["mode"] = "ok"
    r_ok = client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "Recover test"}, headers=hdr)
    assert r_ok.status_code == 200 and r_ok.json()["reply"] == "Recovered reply"

    # 3. Simulated DB persistence failure after model response -> no fabricated assistant reply, then recovery succeeds
    orig_append = repo.append_voice_turn
    fail_once = {"armed": True}

    def flaky_append(*args, **kwargs):
        if fail_once["armed"] and kwargs.get("role") == "assistant":
            fail_once["armed"] = False
            raise psycopg.OperationalError("simulated transient DB disconnect")
        return orig_append(*args, **kwargs)

    repo.append_voice_turn = flaky_append  # type: ignore[method-assign]
    try:
        with pytest.raises((psycopg.OperationalError, TextAgentError)):
            asyncio.run(
                execute_text_agent_turn(
                    tenant_id=tenant,
                    session_id=sid,
                    user_message="DB drop mid-turn",
                    actor_id="user-3d12",
                    raw_token=tok,
                    model_repo=repo,
                    model_manager=mm,
                    strict_mode=True,
                )
            )
    finally:
        repo.append_voice_turn = orig_append  # type: ignore[method-assign]

    # Verify lock released and subsequent request succeeds
    r_ok2 = client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "After DB recovery"}, headers=hdr)
    assert r_ok2.status_code == 200 and r_ok2.json()["reply"] == "Recovered reply"


def test_02_worker_loss_fencing_and_idempotent_reconciliation(isolated_3d12_db):
    client, repo, _, _, _, _ = _setup_env(isolated_3d12_db)
    tenant = _uid("tenant-3d12-wk")
    repo.upsert_model_config(tenant, {"model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True})
    ag = _uid("ag-3d12-wk")
    repo.upsert_agent(
        tenant,
        {
            "agent_id": ag,
            "name": "Worker Resilience Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Helpful.",
            "enabled": True,
        },
    )
    wk_id = _uid("wk-3d12")
    repo.register_worker(
        worker_id=wk_id,
        tenant_id=tenant,
        runtime_instance_id="inst-3d12",
        capabilities=["text"],
        max_capacity=5,
        heartbeat_ttl_sec=60.0,
    )
    sid = _uid("sess-wk-3d12")
    own = repo.reserve_agent_session(session_id=sid, tenant_id=tenant, agent_id=ag, worker_id=wk_id, lease_ttl_sec=60.0)
    gen1 = own["fencing_generation"]

    # Expire worker heartbeat and run reconciliation twice (must be idempotent)
    with repo.tenant_context(tenant) as cur:
        cur.execute("UPDATE runtime_workers SET lease_expires_at = %s WHERE worker_id = %s;", (time.time() - 30.0, wk_id))

    r1 = repo.reconcile_stale_workers_and_sessions(tenant_id=tenant, worker_grace_sec=0.0)
    assert wk_id in r1["reconciled_workers"] and sid in r1["reconciled_sessions"]
    r2 = repo.reconcile_stale_workers_and_sessions(tenant_id=tenant, worker_grace_sec=0.0)
    assert r2["reconciled_workers"] == [] and r2["reconciled_sessions"] == []

    # Stale worker cannot renew lease or activate session with old fencing_generation
    with pytest.raises(SessionOwnershipError):
        repo.renew_agent_session_lease(session_id=sid, tenant_id=tenant, agent_id=ag, worker_id=wk_id, expected_generation=gen1)
    with pytest.raises(SessionOwnershipError):
        repo.activate_agent_session(session_id=sid, tenant_id=tenant, agent_id=ag, worker_id=wk_id, expected_generation=gen1)

    # /ops/summary accurately reports UNHEALTHY worker
    hdr = {"Authorization": f"Bearer {_make_token(tenant)}"}
    ops = client.get("/api/v1/ops/summary", headers=hdr).json()
    assert ops["workers"]["state_counts"]["UNHEALTHY"] == 1


def test_03_interrupted_tool_execution_boundaries_and_stale_recovery(isolated_3d12_db):
    client, repo, mm, n8n_bridge, _, n8n_calls = _setup_env(isolated_3d12_db)
    tenant = _uid("tenant-3d12-tool")
    repo.store_tenant_credential(tenant_id=tenant, provider="openrouter", raw_api_key="sk-or-v1-3d12-tool")
    repo.upsert_model_config(tenant, {"model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True})
    ag = _uid("ag-3d12-tool")
    repo.upsert_agent(
        tenant,
        {
            "agent_id": ag,
            "name": "Tool Resilience Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Helpful.",
            "enabled": True,
            "voice_config": {
                "enabled_tools": ["mcp_lookup"],
                "n8n_workflows": ["refund_customer"],
                "n8n_webhook_url": "https://n8n.example.com/webhook/agent",
                "n8n_workflow_policies": {
                    "refund_customer": {"enabled": True, "risk_level": "destructive_financial", "requires_human_approval": True}
                },
            },
        },
    )
    tok_req = _make_token(tenant, principal_id="req-3d12")
    tok_app = _make_token(tenant, principal_id="app-3d12")
    hdr_req = {"Authorization": f"Bearer {tok_req}"}
    sid = client.post("/api/v1/text/sessions", json={"agent_id": ag}, headers=hdr_req).json()["session"]["session_id"]

    # 1. Unapproved PENDING_APPROVAL tool cannot be executed (409)
    tc_unapp = _uid("tc-unapp")
    repo.register_tool_execution(
        tenant_id=tenant,
        tool_execution_id=tc_unapp,
        tool_name="refund_customer",
        arguments={"amount": 10},
        requires_human_approval=True,
        request_token=tok_req,
        session_id=sid,
        agent_id=ag,
    )
    assert client.post(f"/api/v1/tools/{tc_unapp}/execute", headers=hdr_req).status_code == 409

    # 2. External dispatch succeeds, then commit_tool_execution fails -> UNKNOWN (never FAILED) and no redispatch
    tc_commit_fail = _uid("tc-cf")
    repo.register_tool_execution(
        tenant_id=tenant,
        tool_execution_id=tc_commit_fail,
        tool_name="refund_customer",
        arguments={"amount": 20},
        requires_human_approval=True,
        request_token=tok_req,
        session_id=sid,
        agent_id=ag,
    )
    repo.approve_tool_execution(tenant_id=tenant, tool_execution_id=tc_commit_fail, approval_token=tok_app)

    orig_commit = repo.commit_tool_execution
    repo.commit_tool_execution = lambda *a, **kw: (_ for _ in ()).throw(psycopg.OperationalError("commit lost"))  # type: ignore[method-assign]
    n8n_calls["count"] = 0
    n8n_calls["mode"] = "ok"
    try:
        res_cf = asyncio.run(
            mm.execute_approved_tool_execution(
                tenant_id=tenant,
                tool_execution_id=tc_commit_fail,
                continuation_requested_by="exec-3d12",
                n8n_bridge=n8n_bridge,
            )
        )
    finally:
        repo.commit_tool_execution = orig_commit  # type: ignore[method-assign]

    assert res_cf["status"] == "UNKNOWN" and res_cf["reconciliation_required"] is True
    assert n8n_calls["count"] == 1
    assert repo.get_tool_execution_record(tenant, tc_commit_fail)["status"] == "UNKNOWN"
    assert client.post(f"/api/v1/tools/{tc_commit_fail}/execute", headers=hdr_req).status_code == 409

    # 3. Stale EXECUTING recovery + late nonce fencing + authoritative reconciliation
    tc_stale = _uid("tc-stale")
    repo.register_tool_execution(
        tenant_id=tenant,
        tool_execution_id=tc_stale,
        tool_name="refund_customer",
        arguments={"amount": 30},
        requires_human_approval=True,
        request_token=tok_req,
        session_id=sid,
        agent_id=ag,
    )
    repo.approve_tool_execution(tenant_id=tenant, tool_execution_id=tc_stale, approval_token=tok_app)
    stale_nonce = repo.start_tool_execution_fenced(tenant, tc_stale)
    with repo.tenant_context(tenant) as cur:
        cur.execute("UPDATE model_tool_executions SET heartbeat_at = %s WHERE tool_execution_id = %s;", (time.time() - 120.0, tc_stale))

    recovered = repo.recover_stale_executions(stale_timeout_sec=30.0, tenant_id=tenant)
    assert any(r["tool_execution_id"] == tc_stale for r in recovered)
    assert repo.get_tool_execution_record(tenant, tc_stale)["status"] == "UNKNOWN"

    # Late commit with stale_nonce is fenced out
    with pytest.raises(InvalidStateTransitionError):
        repo.commit_tool_execution(tenant, tc_stale, {"ok": True}, expected_nonce=stale_nonce)

    # Authoritative reconciliation transitions UNKNOWN -> COMMITTED
    repo.reconcile_tool_execution(tenant, tc_stale, "COMMITTED", result_payload={"ok": True}, reconciled_by="ops-admin")
    assert repo.get_tool_execution_record(tenant, tc_stale)["status"] == "COMMITTED"

    # 4. Ambiguous MCP return -> UNKNOWN, blocks redispatch
    class AmbiguousMCPBridge:
        async def execute_tool(self, **kwargs):
            return {"status": "unknown_reconciliation_required", "reconciliation_required": True, "error": "mcp timeout"}

    tc_mcp = _uid("tc-mcp-amb")
    repo.register_tool_execution(
        tenant_id=tenant,
        tool_execution_id=tc_mcp,
        tool_name="mcp_lookup",
        arguments={"id": "1"},
        requires_human_approval=True,
        request_token=tok_req,
        session_id=sid,
        agent_id=ag,
    )
    repo.approve_tool_execution(tenant_id=tenant, tool_execution_id=tc_mcp, approval_token=tok_app)
    res_mcp = asyncio.run(
        mm.execute_approved_tool_execution(
            tenant_id=tenant,
            tool_execution_id=tc_mcp,
            continuation_requested_by="exec-3d12",
            mcp_bridge=AmbiguousMCPBridge(),
        )
    )
    assert res_mcp["status"] == "UNKNOWN" and res_mcp["reconciliation_required"] is True
    assert client.post(f"/api/v1/tools/{tc_mcp}/execute", headers=hdr_req).status_code == 409

    ops = client.get("/api/v1/ops/summary", headers=hdr_req).json()
    assert ops["executions"]["unknown"] == 2
    assert ops["executions"]["committed"] == 1
