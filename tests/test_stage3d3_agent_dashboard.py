"""
Stage 3D.3: Text-Agent Management Dashboard Tests (Offline)
Verifies static dashboard serving, XSS/secret safety, and full backend API workflows
against isolated PostgreSQL `nexus_step2e_test` (never touches `nexus_telephony`).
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

SIGNING_KEY = "stage3d3-test-signing-key-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d3_db():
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


def _make_token(tenant_id: str, *, exp_offset: int = 600) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": "dash-user-3d3",
            "tenant_id": tenant_id,
            "permissions": ["agent:read", "agent:write", "model:read", "model:write"],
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


def test_01_static_dashboard_assets_xss_safety_and_voice_isolation(isolated_3d3_db):
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = _make_repo(isolated_3d3_db, auth=auth)
    deps = ControlPlaneDependencies(
        authenticator=auth,
        model_repo=repo,
        control_store=repo,
        strict_mode=True,
        require_livekit_dispatch=False,
    )
    client = TestClient(create_control_plane_app(deps, mount_static_ui=True))

    # Dedicated /agents surface & assets
    r_html = client.get("/agents")
    assert r_html.status_code == 200
    assert "Text-Agent Management" in r_html.text
    assert 'id="field-tenant-id"' not in r_html.text  # No user-editable tenant_id

    r_css = client.get("/agents.css")
    assert r_css.status_code == 200

    r_js = client.get("/agents.js")
    assert r_js.status_code == 200
    assert "innerHTML" not in r_js.text  # Strictly textContent-safe rendering
    assert "sk-or-" not in r_js.text

    if shutil.which("node"):
        js_path = VOICE_AGENT_DIR / "src" / "web" / "static" / "agents.js"
        chk = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True)
        assert chk.returncode == 0, chk.stderr

    # Voice demo at / remains untouched
    r_voice = client.get("/")
    assert r_voice.status_code == 200
    assert "AI Voice Agent" in r_voice.text


def test_02_dashboard_api_workflows_auth_conflicts_and_untrusted_text(isolated_3d3_db):
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = _make_repo(isolated_3d3_db, auth=auth)
    tenant_a = _uid("tenant-3d3-a")
    tenant_b = _uid("tenant-3d3-b")

    repo.upsert_model_config(tenant_a, {"model_id": "openai/gpt-4o-mini", "credential_mode": "CENTRAL", "enabled": True})
    mm = ModelManager(
        persistence=repo,
        pricing_catalogue=PricingCatalogue(),
        execution_mode=ExecutionMode.LIVE_ONLY,
        require_persistence=True,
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
    client = TestClient(create_control_plane_app(deps, mount_static_ui=True))

    tok_a = _make_token(tenant_a)
    tok_b = _make_token(tenant_b)
    tok_exp = _make_token(tenant_a, exp_offset=-60)
    hdr_a = {"Authorization": f"Bearer {tok_a}"}
    hdr_b = {"Authorization": f"Bearer {tok_b}"}

    # Expired auth rejected 401
    assert client.get("/api/v1/agents", headers={"Authorization": f"Bearer {tok_exp}"}).status_code == 401

    # Whoami & Models for dashboard hydration
    assert client.get("/api/v1/runtime/whoami", headers=hdr_a).json()["tenant_id"] == tenant_a
    models = client.get("/api/v1/models", headers=hdr_a).json()["models"]
    assert any(m["model_id"] == "openai/gpt-4o-mini" for m in models)

    # Create with untrusted HTML/XSS-like strings + secret in payload
    xss_name = '<img src=x onerror=alert(1)>'
    r_cr = client.post(
        "/api/v1/agents",
        json={
            "agent_id": "dash-ag-1",
            "name": xss_name,
            "description": "<script>alert('xss')</script>",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "CENTRAL",
            "create_only": True,
            "voice_config": {"api_key": "sk-or-v1-secret-should-redact"},
        },
        headers=hdr_a,
    )
    assert r_cr.status_code == 200, r_cr.text
    assert r_cr.json()["agent"]["name"] == xss_name
    assert "sk-or-v1-secret-should-redact" not in r_cr.text

    # Tenant B cannot see Tenant A's agent
    assert client.get("/api/v1/agents", headers=hdr_b).json()["agents"] == []
    assert client.get("/api/v1/agents/dash-ag-1", headers=hdr_b).status_code == 404

    # Edit with expected_version=1 succeeds, stale expected_version=1 returns 409
    r_up = client.put(
        "/api/v1/agents/dash-ag-1",
        json={"name": "Clean Name", "expected_version": 1},
        headers=hdr_a,
    )
    assert r_up.status_code == 200 and r_up.json()["agent"]["version"] == 2
    assert client.put("/api/v1/agents/dash-ag-1", json={"name": "Stale", "expected_version": 1}, headers=hdr_a).status_code == 409

    # Lifecycle: disable -> enable -> revoke -> status & audit
    assert client.post("/api/v1/agents/dash-ag-1/disable", json={"expected_version": 2}, headers=hdr_a).status_code == 200
    assert client.post("/api/v1/agents/dash-ag-1/enable", json={"expected_version": 3}, headers=hdr_a).status_code == 200
    assert client.post("/api/v1/agents/dash-ag-1/revoke", json={"expected_version": 4, "reason": "Retired"}, headers=hdr_a).status_code == 200

    r_st = client.get("/api/v1/agents/dash-ag-1/status", headers=hdr_a)
    assert r_st.status_code == 200 and r_st.json()["status"]["revoked"] is True

    r_au = client.get("/api/v1/agents/dash-ag-1/audit", headers=hdr_a)
    assert r_au.status_code == 200 and len(r_au.json()["events"]) >= 5
    assert "sk-or-v1-secret-should-redact" not in r_au.text
