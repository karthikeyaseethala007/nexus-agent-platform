"""
Stage 3D.5: Conversation Discovery & Resumption Tests (Offline)
Runs against isolated PostgreSQL `nexus_step2e_test` (never touches `nexus_telephony`).
"""

from __future__ import annotations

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
from src.web.server import ControlPlaneDependencies, create_control_plane_app

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"

SIGNING_KEY = "stage3d5-test-signing-key-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d5_db():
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


def _make_token(tenant_id: str) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": "user-3d5",
            "tenant_id": tenant_id,
            "permissions": ["agent:read", "agent:write", "model:read"],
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


def test_01_conversation_discovery_pagination_isolation_ended_and_revoked(isolated_3d5_db):
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = _make_repo(isolated_3d5_db, auth=auth)
    tenant_a = _uid("tenant-3d5-a")
    tenant_b = _uid("tenant-3d5-b")
    ag_a = _uid("ag-3d5-a")
    ag_b = _uid("ag-3d5-b")

    repo.store_tenant_credential(tenant_id=tenant_a, provider="openrouter", raw_api_key="sk-or-v1-3d5-secret")
    repo.store_tenant_credential(tenant_id=tenant_b, provider="openrouter", raw_api_key="sk-or-v1-3d5-secret-b")
    repo.upsert_model_config(tenant_a, {"model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True})
    repo.upsert_model_config(tenant_b, {"model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True})
    repo.upsert_agent(tenant_a, {"agent_id": ag_a, "name": "Alpha Bot", "model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "system_prompt": "SECRET_PROMPT_SHOULD_NOT_LEAK", "enabled": True})
    repo.upsert_agent(tenant_b, {"agent_id": ag_b, "name": "Beta Bot", "model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True})

    def ok_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "or-3d5",
                "model": "openai/gpt-4o-mini",
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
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
    mm.register_adapter(ProviderType.OPENROUTER, OpenRouterAdapter(http_transport=httpx.MockTransport(ok_handler)))

    deps = ControlPlaneDependencies(
        authenticator=auth,
        model_repo=repo,
        control_store=repo,
        model_manager=mm,
        strict_mode=True,
        require_livekit_dispatch=False,
    )
    client = TestClient(create_control_plane_app(deps, mount_static_ui=True))
    hdr_a = {"Authorization": f"Bearer {_make_token(tenant_a)}"}
    hdr_b = {"Authorization": f"Bearer {_make_token(tenant_b)}"}

    # Empty state
    assert client.get("/api/v1/text/sessions", headers=hdr_a).json()["sessions"] == []

    # Create 25 sessions for tenant A (tests pagination + deterministic ordering) and 1 for tenant B
    sids_a = []
    for _ in range(25):
        r = client.post("/api/v1/text/sessions", json={"agent_id": ag_a}, headers=hdr_a)
        assert r.status_code == 200
        sids_a.append(r.json()["session"]["session_id"])
    sid_b = client.post("/api/v1/text/sessions", json={"agent_id": ag_b}, headers=hdr_b).json()["session"]["session_id"]

    # End second session, then touch first session so its last_activity_at becomes newest
    assert client.post(f"/api/v1/text/sessions/{sids_a[1]}/end", json={"reason": "DONE"}, headers=hdr_a).status_code == 200
    assert client.post(f"/api/v1/text/sessions/{sids_a[0]}/messages", json={"message": "bump"}, headers=hdr_a).status_code == 200

    # Page 1 (limit=10)
    p1 = client.get("/api/v1/text/sessions?limit=10&offset=0", headers=hdr_a).json()
    assert len(p1["sessions"]) == 10 and p1["has_more"] is True
    assert p1["sessions"][0]["session_id"] == sids_a[0]
    assert p1["sessions"][0]["agent_name"] == "Alpha Bot"
    assert p1["sessions"][0]["turn_count"] == 2
    assert "SECRET_PROMPT_SHOULD_NOT_LEAK" not in str(p1)
    assert "sk-or-v1" not in str(p1)

    # Page 3 (offset=20, limit=10) -> 5 remaining, has_more=False
    p3 = client.get("/api/v1/text/sessions?limit=10&offset=20", headers=hdr_a).json()
    assert len(p3["sessions"]) == 5 and p3["has_more"] is False

    # Exclude ended sessions
    active_only = client.get("/api/v1/text/sessions?limit=50&include_ended=false", headers=hdr_a).json()
    assert len(active_only["sessions"]) == 24
    assert all(s["session_id"] != sids_a[1] for s in active_only["sessions"])

    # Tenant B isolation
    b_list = client.get("/api/v1/text/sessions", headers=hdr_b).json()["sessions"]
    assert [s["session_id"] for s in b_list] == [sid_b]

    # Revoking agent reflects agent_revoked=True in discovery
    repo.revoke_agent(tenant_a, ag_a)
    rev_check = client.get("/api/v1/text/sessions?limit=1", headers=hdr_a).json()["sessions"][0]
    assert rev_check["agent_revoked"] is True

    # Resume session history
    hist = client.get(f"/api/v1/text/sessions/{sids_a[0]}/history", headers=hdr_a)
    assert hist.status_code == 200 and len(hist.json()["turns"]) == 2

    # /chat sidebar HTML & JS checks
    assert 'id="sessions-list"' in client.get("/chat").text
    assert 'id="btn-load-more-sessions"' in client.get("/chat").text
    if shutil.which("node"):
        chk = subprocess.run(["node", "--check", str(VOICE_AGENT_DIR / "src" / "web" / "static" / "chat.js")], capture_output=True, text=True)
        assert chk.returncode == 0, chk.stderr
