"""
Stage 3D.9: Text Conversation Discovery & Session Resume Tests (Offline)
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
from src.web.server import ControlPlaneDependencies, create_control_plane_app

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"

SIGNING_KEY = "stage3d9-test-signing-key-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d9_db():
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
    principal_id: str = "user-3d9",
    permissions: Optional[List[str]] = None,
    exp_offset: int = 600,
) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": principal_id,
            "tenant_id": tenant_id,
            "permissions": permissions if permissions is not None else ["agent:read", "agent:write", "model:read"],
            "iat": now,
            "exp": now + exp_offset,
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

    def or_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        last_user = next((m["content"] for m in reversed(body["messages"]) if m["role"] == "user"), "")
        return httpx.Response(
            200,
            json={
                "id": "or-3d9",
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": f"Echo: {last_user}"},
                    }
                ],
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
    deps = ControlPlaneDependencies(
        authenticator=auth,
        model_repo=repo,
        control_store=repo,
        model_manager=mm,
        strict_mode=True,
        require_livekit_dispatch=False,
    )
    return TestClient(create_control_plane_app(deps, mount_static_ui=True)), repo


def test_01_deterministic_pagination_empty_history_isolation_and_auth_expiry(isolated_3d9_db):
    client, repo = _build_app(isolated_3d9_db)
    tenant_a = _uid("tenant-3d9-a")
    tenant_b = _uid("tenant-3d9-b")
    secret_a = "sk-or-v1-3d9-secret-a"

    for tid, sec in ((tenant_a, secret_a), (tenant_b, "sk-or-v1-3d9-secret-b")):
        repo.store_tenant_credential(tenant_id=tid, provider="openrouter", raw_api_key=sec)
        repo.upsert_model_config(tid, {"model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True})

    ag_a = _uid("ag-3d9-a")
    ag_b = _uid("ag-3d9-b")
    repo.upsert_agent(
        tenant_a,
        {
            "agent_id": ag_a,
            "name": "Discovery Agent A",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Helpful A.",
            "enabled": True,
        },
    )
    repo.upsert_agent(
        tenant_b,
        {
            "agent_id": ag_b,
            "name": "Discovery Agent B",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Helpful B.",
            "enabled": True,
        },
    )

    hdr_a = {"Authorization": f"Bearer {_make_token(tenant_a)}"}
    hdr_b = {"Authorization": f"Bearer {_make_token(tenant_b)}"}

    # Create 5 sessions for Tenant A and force identical timestamps on 3 of them
    sids: List[str] = []
    for _ in range(5):
        r = client.post("/api/v1/text/sessions", json={"agent_id": ag_a}, headers=hdr_a)
        assert r.status_code == 200
        sids.append(r.json()["session"]["session_id"])

    fixed_ts = 1700000000.0
    with repo.tenant_context(tenant_a) as cur:
        for sid in sids[:3]:
            cur.execute(
                "UPDATE agent_session_ownership SET created_at = %s, updated_at = %s WHERE session_id = %s;",
                (fixed_ts, fixed_ts, sid),
            )
        # Make sids[3] and sids[4] newer
        cur.execute(
            "UPDATE agent_session_ownership SET created_at = %s, updated_at = %s WHERE session_id = %s;",
            (fixed_ts + 10, fixed_ts + 10, sids[3]),
        )
        cur.execute(
            "UPDATE agent_session_ownership SET created_at = %s, updated_at = %s WHERE session_id = %s;",
            (fixed_ts + 20, fixed_ts + 20, sids[4]),
        )

    # Create 1 session for Tenant B
    sid_b = client.post("/api/v1/text/sessions", json={"agent_id": ag_b}, headers=hdr_b).json()["session"]["session_id"]

    # Caller-supplied cross-tenant query parameter is rejected (403)
    assert client.get(f"/api/v1/text/sessions?limit=2&offset=0&tenant_id={tenant_b}", headers=hdr_a).status_code == 403

    # Deterministic pagination across pages (limit=2)
    p1 = client.get("/api/v1/text/sessions?limit=2&offset=0", headers=hdr_a)
    assert p1.status_code == 200
    d1 = p1.json()
    assert "tenant_id" not in d1
    assert "tenant_id" not in d1["sessions"][0]
    assert d1["has_more"] is True
    assert len(d1["sessions"]) == 2
    assert d1["sessions"][0]["session_id"] == sids[4]
    assert d1["sessions"][1]["session_id"] == sids[3]

    p2 = client.get("/api/v1/text/sessions?limit=2&offset=2", headers=hdr_a)
    d2 = p2.json()
    assert d2["has_more"] is True
    assert len(d2["sessions"]) == 2

    p3 = client.get("/api/v1/text/sessions?limit=2&offset=4", headers=hdr_a)
    d3 = p3.json()
    assert d3["has_more"] is False
    assert len(d3["sessions"]) == 1

    collected = [s["session_id"] for s in d1["sessions"] + d2["sessions"] + d3["sessions"]]
    assert len(collected) == 5 and set(collected) == set(sids)
    assert sid_b not in collected

    # Empty session history & missing sensitive fields check
    s0 = d1["sessions"][0]
    assert s0["turn_count"] == 0
    assert s0["terminated_at"] is None
    assert "messages" not in s0 and "encrypted_arguments" not in s0 and "credentials" not in s0
    assert secret_a not in str(d1)

    r_empty_hist = client.get(f"/api/v1/text/sessions/{sids[4]}/history", headers=hdr_a)
    assert r_empty_hist.status_code == 200
    assert r_empty_hist.json()["turns"] == []

    # Cross-tenant isolation on history, messages, end
    assert client.get(f"/api/v1/text/sessions/{sid_b}/history", headers=hdr_a).status_code == 404
    assert client.post(f"/api/v1/text/sessions/{sid_b}/messages", json={"message": "hi"}, headers=hdr_a).status_code == 404
    assert client.post(f"/api/v1/text/sessions/{sid_b}/end", json={"reason": "NO"}, headers=hdr_a).status_code == 404

    # Expired JWT & missing permission rejected
    hdr_exp = {"Authorization": f"Bearer {_make_token(tenant_a, exp_offset=-10)}"}
    assert client.get("/api/v1/text/sessions", headers=hdr_exp).status_code == 401
    hdr_no_read = {"Authorization": f"Bearer {_make_token(tenant_a, permissions=['model:read'])}"}
    assert client.get("/api/v1/text/sessions", headers=hdr_no_read).status_code == 403


def test_02_session_resume_ended_history_disabled_revoked_and_chat_ui(isolated_3d9_db):
    client, repo = _build_app(isolated_3d9_db)
    tenant_id = _uid("tenant-3d9-res")
    repo.store_tenant_credential(tenant_id=tenant_id, provider="openrouter", raw_api_key="sk-or-v1-3d9-res")
    repo.upsert_model_config(tenant_id, {"model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True})

    ag_id = _uid("ag-3d9-res")
    repo.upsert_agent(
        tenant_id,
        {
            "agent_id": ag_id,
            "name": "Resume Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Resume helper.",
            "enabled": True,
        },
    )
    hdr = {"Authorization": f"Bearer {_make_token(tenant_id)}"}

    sid = client.post("/api/v1/text/sessions", json={"agent_id": ag_id}, headers=hdr).json()["session"]["session_id"]
    r1 = client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "First turn"}, headers=hdr)
    assert r1.status_code == 200 and r1.json()["reply"] == "Echo: First turn"

    # Resume conversation: load history then send second turn
    hist = client.get(f"/api/v1/text/sessions/{sid}/history", headers=hdr)
    assert hist.status_code == 200 and len(hist.json()["turns"]) == 2
    r2 = client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "Second turn"}, headers=hdr)
    assert r2.status_code == 200 and r2.json()["reply"] == "Echo: Second turn"

    listed = client.get("/api/v1/text/sessions", headers=hdr).json()["sessions"]
    assert listed[0]["session_id"] == sid and listed[0]["turn_count"] == 4

    # Disabled agent blocks new turns on existing session
    ag = repo.get_agent(tenant_id, ag_id)
    repo.set_agent_enabled(tenant_id, ag_id, enabled=False, expected_version=ag["version"])
    assert client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "While disabled"}, headers=hdr).status_code in (403, 409)

    # Re-enable, then end session -> history remains readable, new turns rejected (409)
    ag = repo.get_agent(tenant_id, ag_id)
    repo.set_agent_enabled(tenant_id, ag_id, enabled=True, expected_version=ag["version"])
    assert client.post(f"/api/v1/text/sessions/{sid}/end", json={"reason": "COMPLETE"}, headers=hdr).status_code == 200
    assert len(client.get(f"/api/v1/text/sessions/{sid}/history", headers=hdr).json()["turns"]) == 4
    assert client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "After end"}, headers=hdr).status_code == 409

    # Revoked agent reflected in session list and cannot start new session
    ag = repo.get_agent(tenant_id, ag_id)
    repo.revoke_agent(tenant_id, ag_id, expected_version=ag["version"])
    listed_after = client.get("/api/v1/text/sessions", headers=hdr).json()["sessions"]
    assert listed_after[0]["agent_revoked"] is True
    assert client.post("/api/v1/text/sessions", json={"agent_id": ag_id}, headers=hdr).status_code == 403

    # Verify /chat and /chat.js refresh hooks & token hygiene
    assert client.get("/chat").status_code == 200
    js_text = client.get("/chat.js").text
    assert "loadSessionsPage(true)" in js_text
    assert "renderSessionsList()" in js_text
    assert "localStorage" not in js_text
    assert "sessionStorage" not in js_text
