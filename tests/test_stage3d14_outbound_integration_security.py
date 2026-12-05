"""
Stage 3D.14: Outbound Integration Security & Observability Tests (Offline)
Runs against isolated PostgreSQL `nexus_step2e_test` (never touches `nexus_telephony`).
"""

from __future__ import annotations

import asyncio
import http.server
import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict

import httpx
import jwt
import psycopg
import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
VOICE_AGENT_DIR = ROOT_DIR / "poc" / "voice-agent"
if str(VOICE_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(VOICE_AGENT_DIR))

from src.core.auth import (
    DEFAULT_AUDIENCE,
    DEFAULT_ISSUER,
    AuthenticationBoundaryNotConfiguredError,
    InMemoryJTIRevocationStore,
    JWKSKeyResolver,
    OIDCJWKSUnavailableError,
    PrincipalAuthenticator,
)
from src.core.model_adapters import ChatRequest, OpenRouterAdapter, ProviderResponseError
from src.core.model_manager import ExecutionMode, ModelManager, ProviderType
from src.core.model_persistence import PostgresModelRepository
from src.core.pricing_catalogue import PricingCatalogue
from src.core.schema_migrations import apply_schema_migrations
from src.tools.mcp_bridge import MCPToolBridge, TenantScopedMCPRegistry

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"

SIGNING_KEY = "stage3d14-test-signing-key-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d14_db():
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


def _make_token(tenant_id: str, *, principal_id: str) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": principal_id,
            "tenant_id": tenant_id,
            "permissions": ["agent:read", "agent:write", "tool:read", "tool:execute", "tool:approve"],
            "iat": now,
            "exp": now + 600,
            "jti": uuid.uuid4().hex,
            "iss": DEFAULT_ISSUER,
            "aud": DEFAULT_AUDIENCE,
        },
        SIGNING_KEY,
        algorithm="HS256",
    )


@pytest.mark.asyncio
async def test_01_mcp_timeout_preserves_unknown_and_error_maps_to_failed(isolated_3d14_db):
    os.environ["NEXUS_MASTER_KEK"] = MASTER_KEK_STR
    os.environ["NEXUS_KMS_BACKEND"] = "local_dev"
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = PostgresModelRepository(
        pg_uri=isolated_3d14_db["app_url"],
        maintenance_pg_uri=isolated_3d14_db["maint_url"],
        master_kek=MASTER_KEK_STR.encode("utf-8"),
        authenticator=auth,
        use_pool=False,
    )
    tenant = _uid("tenant-3d14-mcp")
    ag = _uid("ag-3d14-mcp")
    sid = _uid("sess-3d14-mcp")

    repo.store_tenant_credential(tenant_id=tenant, provider="openrouter", raw_api_key="sk-or-v1-3d14")
    repo.upsert_model_config(tenant, {"model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True})
    repo.upsert_agent(
        tenant,
        {
            "agent_id": ag,
            "name": "MCP Security Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Helpful.",
            "enabled": True,
            "voice_config": {"enabled_tools": ["slow_tool", "err_tool"]},
        },
    )
    repo.reserve_agent_session(session_id=sid, tenant_id=tenant, agent_id=ag, worker_id="text-api", lease_ttl_sec=600)

    registry = TenantScopedMCPRegistry(execution_timeout_sec=0.05)

    async def slow_handler(**kwargs):
        await asyncio.sleep(0.3)
        return {"ok": True}

    def err_handler(**kwargs):
        raise RuntimeError("boom")

    registry.register_server_tools(
        tenant_id=tenant,
        server_id="srv-1",
        tools={
            "slow_tool": {
                "manifest": {
                    "risk_level": "HIGH",
                    "requires_out_of_band_auth": True,
                    "input_schema": {"type": "object", "properties": {"x": {"type": "integer"}}, "additionalProperties": False},
                },
                "handler": slow_handler,
            },
            "err_tool": {
                "manifest": {
                    "risk_level": "HIGH",
                    "requires_out_of_band_auth": True,
                    "input_schema": {"type": "object", "properties": {"x": {"type": "integer"}}, "additionalProperties": False},
                },
                "handler": err_handler,
            },
        },
    )
    mcp_bridge = MCPToolBridge(registry=registry, enabled_tools=["slow_tool", "err_tool"], execution_timeout_sec=0.05)

    # Cross-tenant MCP registry isolation
    assert registry.resolve_tool(tenant_id="other-tenant", tool_name="slow_tool") is None
    # High-risk MCP tool blocked without confirmation
    blocked = await mcp_bridge.execute_tool(
        tool_name="slow_tool", arguments={"x": 1}, tenant_id=tenant, agent_id=ag, user_confirmed=False, out_of_band_verified=False
    )
    assert blocked["status"] == "blocked"

    mm = ModelManager(
        persistence=repo,
        pricing_catalogue=PricingCatalogue(),
        execution_mode=ExecutionMode.LIVE_ONLY,
        require_persistence=True,
        allow_direct_provider_fallback=False,
        register_default_openrouter=True,
    )

    # 1. MCP timeout -> UNKNOWN (never COMMITTED!)
    tc_to = _uid("tc-mcp-to")
    repo.register_tool_execution(
        tenant_id=tenant,
        tool_execution_id=tc_to,
        tool_name="slow_tool",
        arguments={"x": 1},
        requires_human_approval=True,
        request_token=_make_token(tenant, principal_id="req-1"),
        session_id=sid,
        agent_id=ag,
    )
    repo.approve_tool_execution(tenant_id=tenant, tool_execution_id=tc_to, approval_token=_make_token(tenant, principal_id="app-1"))
    res_to = await mm.execute_approved_tool_execution(
        tenant_id=tenant,
        tool_execution_id=tc_to,
        continuation_requested_by="exec-1",
        mcp_bridge=mcp_bridge,
    )
    assert res_to["status"] == "UNKNOWN" and res_to["reconciliation_required"] is True
    assert repo.get_tool_execution_record(tenant, tc_to)["status"] == "UNKNOWN"

    # 2. MCP error dict -> FAILED (never COMMITTED!)
    tc_err = _uid("tc-mcp-err")
    repo.register_tool_execution(
        tenant_id=tenant,
        tool_execution_id=tc_err,
        tool_name="err_tool",
        arguments={"x": 2},
        requires_human_approval=True,
        request_token=_make_token(tenant, principal_id="req-1"),
        session_id=sid,
        agent_id=ag,
    )
    repo.approve_tool_execution(tenant_id=tenant, tool_execution_id=tc_err, approval_token=_make_token(tenant, principal_id="app-1"))
    res_err = await mm.execute_approved_tool_execution(
        tenant_id=tenant,
        tool_execution_id=tc_err,
        continuation_requested_by="exec-1",
        mcp_bridge=mcp_bridge,
    )
    assert res_err["status"] == "FAILED"
    assert repo.get_tool_execution_record(tenant, tc_err)["status"] == "FAILED"


@pytest.mark.asyncio
async def test_02_openrouter_and_jwks_redirect_scheme_and_credential_redaction():
    # 1. OpenRouterAdapter disables redirects and scrubs credentials from transport errors
    secret_tok = "sk-or-v1-super-secret-token-3d14"

    def err_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"Failed connecting with Bearer {secret_tok}")

    adapter = OpenRouterAdapter(http_transport=httpx.MockTransport(err_handler))
    client = adapter._build_client()
    assert client.follow_redirects is False
    await client.aclose()

    model_meta = ModelManager(pricing_catalogue=PricingCatalogue()).catalog["openai/gpt-4o-mini"]
    with pytest.raises(ProviderResponseError) as exc_info:
        await adapter.execute_chat(
            ChatRequest(
                tenant_id="t1",
                model_id="openai/gpt-4o-mini",
                messages=[{"role": "user", "content": "hi"}],
            ),
            model_meta,
            secret_tok,
        )
    assert secret_tok not in str(exc_info.value)

    # 2. JWKSKeyResolver rejects non-HTTP(S) schemes and does not follow 302 redirects
    with pytest.raises(AuthenticationBoundaryNotConfiguredError):
        JWKSKeyResolver("file:///etc/passwd")

    redir_target_hits = {"count": 0}

    class _TargetHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            redir_target_hits["count"] += 1
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    class _RedirHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target_port}/jwks.json")
            self.end_headers()

        def log_message(self, *args):
            pass

    t_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TargetHandler)
    target_port = t_srv.server_address[1]
    r_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RedirHandler)
    r_port = r_srv.server_address[1]
    threading.Thread(target=t_srv.serve_forever, daemon=True).start()
    threading.Thread(target=r_srv.serve_forever, daemon=True).start()
    try:
        resolver = JWKSKeyResolver(f"http://127.0.0.1:{r_port}/certs")
        with pytest.raises(OIDCJWKSUnavailableError):
            resolver._refresh_locked(time.time(), force=True)
        assert redir_target_hits["count"] == 0
    finally:
        r_srv.shutdown()
        t_srv.shutdown()
        r_srv.server_close()
        t_srv.server_close()
