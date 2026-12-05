"""
Stage 3D.7: Nexus Operational Readiness & Observability Tests (Offline)
Runs against isolated PostgreSQL `nexus_step2e_test` (never touches `nexus_telephony`).
"""

from __future__ import annotations

import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import jwt
import psycopg
import pytest
from fastapi.testclient import TestClient

ROOT_DIR = Path(__file__).resolve().parents[1]
VOICE_AGENT_DIR = ROOT_DIR / "poc" / "voice-agent"
if str(VOICE_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(VOICE_AGENT_DIR))

from src.core.auth import DEFAULT_AUDIENCE, DEFAULT_ISSUER, InMemoryJTIRevocationStore, PrincipalAuthenticator
from src.core.model_manager import ExecutionMode, ModelManager
from src.core.model_persistence import PostgresModelRepository
from src.core.pricing_catalogue import PricingCatalogue
from src.core.schema_migrations import apply_schema_migrations
from src.web.server import ControlPlaneDependencies, create_control_plane_app

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"

SIGNING_KEY = "stage3d7-test-signing-key-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d7_db():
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


def _build_app(db_urls: Dict[str, str], *, with_repo: bool = True):
    os.environ["NEXUS_MASTER_KEK"] = MASTER_KEK_STR
    os.environ["NEXUS_KMS_BACKEND"] = "local_dev"
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = (
        PostgresModelRepository(
            pg_uri=db_urls["app_url"],
            maintenance_pg_uri=db_urls["maint_url"],
            master_kek=MASTER_KEK_STR.encode("utf-8"),
            authenticator=auth,
            use_pool=False,
        )
        if with_repo
        else None
    )
    mm = ModelManager(
        persistence=repo,
        pricing_catalogue=PricingCatalogue(),
        execution_mode=ExecutionMode.LIVE_ONLY,
        require_persistence=False,
        allow_direct_provider_fallback=False,
        register_default_openrouter=True,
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


def test_01_to_09_ops_summary_isolation_counts_usage_workers_and_redaction(isolated_3d7_db):
    client, repo = _build_app(isolated_3d7_db, with_repo=True)
    tenant_a = _uid("tenant-ops-a")
    tenant_b = _uid("tenant-ops-b")
    secret_key = "sk-or-v1-secret-ops-3d7-never-leak"

    repo.store_tenant_credential(tenant_id=tenant_a, provider="openrouter", raw_api_key=secret_key)
    repo.upsert_model_config(tenant_a, {"model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True})

    # Agents: 1 enabled, 1 disabled, 1 revoked
    ag_en = _uid("ag-en")
    ag_dis = _uid("ag-dis")
    ag_rev = _uid("ag-rev")
    for aid, en in ((ag_en, True), (ag_dis, False), (ag_rev, True)):
        repo.upsert_agent(
            tenant_a,
            {
                "agent_id": aid,
                "name": f"Agent {aid}",
                "model_id": "openai/gpt-4o-mini",
                "credential_mode": "TENANT",
                "system_prompt": "Ops test agent.",
                "enabled": en,
            },
        )
    repo.revoke_agent(tenant_a, ag_rev, reason="Retired")

    # Sessions: 1 active, 1 completed
    s_act = _uid("sess-act")
    s_end = _uid("sess-end")
    repo.reserve_agent_session(session_id=s_act, tenant_id=tenant_a, agent_id=ag_en, worker_id="w-ops-1", lease_ttl_sec=600)
    repo.reserve_agent_session(session_id=s_end, tenant_id=tenant_a, agent_id=ag_en, worker_id="w-ops-1", lease_ttl_sec=600)
    repo.terminate_agent_session(session_id=s_end, tenant_id=tenant_a, agent_id=ag_en, worker_id="w-ops-1")

    # Tool executions: PENDING_APPROVAL, PENDING (approved), COMMITTED, FAILED, UNKNOWN
    tok_req = _make_token(tenant_a, principal_id="req-ops")
    tok_app = _make_token(tenant_a, principal_id="app-ops")

    tc_pa = _uid("tc-pa")
    tc_pe = _uid("tc-pe")
    tc_com = _uid("tc-com")
    tc_fail = _uid("tc-fail")
    tc_unk = _uid("tc-unk")
    for tc in (tc_pa, tc_pe, tc_com, tc_fail, tc_unk):
        repo.register_tool_execution(
            tenant_id=tenant_a,
            tool_execution_id=tc,
            tool_name="refund_customer",
            arguments={"secret_arg": "top-secret-payload-999", "amount": 50},
            requires_human_approval=True,
            request_token=tok_req,
            session_id=s_act,
            agent_id=ag_en,
        )
    repo.approve_tool_execution(tenant_id=tenant_a, tool_execution_id=tc_pe, approval_token=tok_app)

    repo.approve_tool_execution(tenant_id=tenant_a, tool_execution_id=tc_com, approval_token=tok_app)
    n_com = repo.start_tool_execution_fenced(tenant_a, tc_com)
    repo.commit_tool_execution(tenant_a, tc_com, {"ok": True}, expected_nonce=n_com)

    repo.approve_tool_execution(tenant_id=tenant_a, tool_execution_id=tc_fail, approval_token=tok_app)
    n_fail = repo.start_tool_execution_fenced(tenant_a, tc_fail)
    repo.fail_tool_execution(tenant_a, tc_fail, f"Error with {secret_key}", is_ambiguous=False, expected_nonce=n_fail)

    repo.approve_tool_execution(tenant_id=tenant_a, tool_execution_id=tc_unk, approval_token=tok_app)
    n_unk = repo.start_tool_execution_fenced(tenant_a, tc_unk)
    repo.fail_tool_execution(tenant_a, tc_unk, "Network timeout", is_ambiguous=True, expected_nonce=n_unk)

    # Workers: 1 HEALTHY
    repo.register_worker(
        worker_id=_uid("wk-ops"),
        tenant_id=tenant_a,
        runtime_instance_id="inst-1",
        capabilities=["text", "tools"],
        max_capacity=10,
        heartbeat_ttl_sec=60.0,
    )

    # Usage ledger + missing-usage UNKNOWN budget reservation
    repo.record_usage(
        tenant_id=tenant_a,
        model_id="openai/gpt-4o-mini",
        provider="openrouter",
        prompt_tokens=100,
        cached_tokens=20,
        completion_tokens=50,
        cost_usd=0.00125,
        agent_id=ag_en,
        credential_mode="TENANT",
        request_id=_uid("req-u1"),
    )
    with repo.tenant_context(tenant_a) as cur:
        cur.execute(
            """
            INSERT INTO openrouter_budget_reservations
            (reservation_id, tenant_id, session_id, provider, model_id, credential_mode, request_id,
             reserved_amount_usd, status, expires_at, created_at, updated_at)
            VALUES (%s, %s, %s, 'openrouter', 'openai/gpt-4o-mini', 'TENANT', %s, 0.05, 'UNKNOWN', %s, %s, %s);
            """,
            (_uid("res-unk"), tenant_a, s_act, _uid("req-res-unk"), time.time() + 60.0, time.time(), time.time()),
        )

    # Auth & permissions enforcement
    assert client.get("/api/v1/ops/summary").status_code == 401
    hdr_no_perm = {"Authorization": f"Bearer {_make_token(tenant_a, principal_id='np', permissions=['model:read'])}"}
    assert client.get("/api/v1/ops/summary", headers=hdr_no_perm).status_code == 403

    hdr_no_usage = {"Authorization": f"Bearer {_make_token(tenant_a, principal_id='nu', permissions=['agent:read'])}"}
    r_nu = client.get("/api/v1/ops/summary", headers=hdr_no_usage)
    assert r_nu.status_code == 200
    assert r_nu.json()["usage"]["available"] is False

    # Full ops summary for Tenant A
    hdr_a = {"Authorization": f"Bearer {_make_token(tenant_a, principal_id='ops-a')}"}
    r_a = client.get("/api/v1/ops/summary", headers=hdr_a)
    assert r_a.status_code == 200, r_a.text
    body = r_a.json()

    assert body["health"]["database_connected"] is True
    assert body["agents"]["total"] == 3
    assert body["agents"]["enabled"] == 1
    assert body["agents"]["disabled"] == 1
    assert body["agents"]["revoked"] == 1

    assert body["sessions"]["active"] == 1
    assert body["sessions"]["completed"] == 1

    ex = body["executions"]
    assert ex["pending_approval"] == 1
    assert ex["pending_execution"] == 1
    assert ex["committed"] == 1
    assert ex["failed"] == 1
    assert ex["unknown"] == 1
    assert len(ex["unknown_executions"]) == 1
    assert ex["unknown_executions"][0]["tool_execution_id"] == tc_unk

    assert body["workers"]["registered_workers"] == 1
    assert body["workers"]["state_counts"]["HEALTHY"] == 1
    assert body["workers"]["total_capacity"] == 10

    u = body["usage"]
    assert u["available"] is True
    assert u["total_requests"] == 1
    assert u["total_tokens"] == 150
    assert abs(u["recorded_cost_usd"] - 0.00125) < 1e-9
    assert u["unknown_or_unreconciled_reservations"] == 1
    assert u["missing_usage_records"] == 1

    # Onboarding & backup visibility
    assert body["onboarding"]["configured_providers"][0]["provider"] == "openrouter"
    assert body["backup"]["available"] is False
    assert body["backup"]["verification_status"] == "UNAVAILABLE"

    # Redaction: no secrets, no raw tool arguments, no encrypted_arguments
    serialized = str(body)
    assert secret_key not in serialized
    assert "top-secret-payload-999" not in serialized
    assert "encrypted_arguments" not in serialized
    assert "wrapped_dek" not in serialized

    # Tenant B isolation: sees zeros, never Tenant A's data
    hdr_b = {"Authorization": f"Bearer {_make_token(tenant_b, principal_id='ops-b')}"}
    r_b = client.get("/api/v1/ops/summary", headers=hdr_b)
    assert r_b.status_code == 200
    b_body = r_b.json()
    assert b_body["agents"]["total"] == 0
    assert b_body["sessions"]["total"] == 0
    assert b_body["executions"]["total"] == 0
    assert b_body["workers"]["registered_workers"] == 0
    assert b_body["usage"]["total_requests"] == 0
    assert b_body["errors"] == []


def test_10_11_unavailable_db_graceful_and_ops_static_assets(isolated_3d7_db):
    client_no_db, _ = _build_app(isolated_3d7_db, with_repo=False)
    tenant = _uid("tenant-nodb")
    hdr = {"Authorization": f"Bearer {_make_token(tenant, principal_id='ops-nodb')}"}

    r_degraded = client_no_db.get("/api/v1/ops/summary", headers=hdr)
    assert r_degraded.status_code == 200
    deg = r_degraded.json()
    assert deg["health"]["control_plane"] == "degraded"
    assert deg["health"]["database_connected"] is False
    assert deg["agents"]["available"] is False
    assert deg["sessions"]["available"] is False
    assert deg["executions"]["available"] is False
    assert deg["workers"]["available"] is False
    assert deg["usage"]["available"] is False
    assert deg["backup"]["available"] is False

    # Static /ops, /ops.js, /ops.css, and nav links in /agents & /chat
    for path in ("/ops", "/agents", "/chat"):
        r_html = client_no_db.get(path)
        assert r_html.status_code == 200
        assert 'href="/ops"' in r_html.text
        assert 'href="/agents"' in r_html.text
        assert 'href="/chat"' in r_html.text
        assert 'href="/"' in r_html.text

    r_js = client_no_db.get("/ops.js")
    assert r_js.status_code == 200
    assert "localStorage" not in r_js.text
    assert "sessionStorage" not in r_js.text
    assert "innerHTML" not in r_js.text
    assert client_no_db.get("/ops.css").status_code == 200
