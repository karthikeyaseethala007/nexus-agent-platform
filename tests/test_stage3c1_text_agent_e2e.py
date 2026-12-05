"""
Stage 3C.1: Core Text-Agent Integration E2E Tests (Offline)
Runs against isolated PostgreSQL test DB `nexus_step2e_test` (never touches `nexus_telephony`).
Zero live OpenRouter, n8n, or voice/LiveKit requests.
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

from src.core.auth import (
    DEFAULT_AUDIENCE,
    DEFAULT_ISSUER,
    InMemoryJTIRevocationStore,
    PrincipalAuthenticator,
)
from src.core.model_adapters import OpenRouterAdapter
from src.core.model_manager import (
    ExecutionMode,
    ModelManager,
    ModelMetadata,
    ProviderType,
)
from src.core.model_persistence import PostgresModelRepository
from src.core.pricing_catalogue import PricingCatalogue
from src.core.schema_migrations import apply_schema_migrations
from src.tools.mcp_bridge import MCPToolBridge, TenantScopedMCPRegistry
from src.tools.n8n_bridge import N8NWorkflowBridge
from src.web.server import ControlPlaneDependencies, create_control_plane_app

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"

SIGNING_KEY = "stage3c1-test-signing-key-at-least-32-bytes-long!"
N8N_SECRET = "stage3c1-n8n-webhook-secret-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3c1_db():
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
    yield {
        "admin_url": ADMIN_TEST_DB_URL,
        "app_url": APP_TEST_DB_URL,
        "maint_url": MAINT_TEST_DB_URL,
    }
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
    *,
    tenant_id: str,
    principal_id: str = "user-3c1",
    permissions: Optional[List[str]] = None,
) -> str:
    now = int(time.time())
    payload = {
        "sub": principal_id,
        "tenant_id": tenant_id,
        "permissions": permissions
        or [
            "agent:read",
            "agent:write",
            "model:read",
            "model:write",
            "tool:read",
            "tool:execute",
            "tool:approve",
            "tool:reject",
        ],
        "iat": now,
        "exp": now + 600,
        "jti": uuid.uuid4().hex,
        "iss": DEFAULT_ISSUER,
        "aud": DEFAULT_AUDIENCE,
    }
    return jwt.encode(payload, SIGNING_KEY, algorithm="HS256")


def _make_repo(db_urls: Dict[str, str], authenticator: Optional[Any] = None) -> PostgresModelRepository:
    os.environ["NEXUS_MASTER_KEK"] = MASTER_KEK_STR
    os.environ["NEXUS_KMS_BACKEND"] = "local_dev"
    return PostgresModelRepository(
        pg_uri=db_urls["app_url"],
        maintenance_pg_uri=db_urls["maint_url"],
        master_kek=MASTER_KEK_STR.encode("utf-8"),
        authenticator=authenticator,
        use_pool=False,
    )


def _setup_tenant_agent(
    repo: PostgresModelRepository,
    *,
    tenant_id: str,
    agent_id: str,
    model_id: str = "openai/gpt-4o-mini",
    enabled: bool = True,
    revoked: bool = False,
    enabled_tools: Optional[List[str]] = None,
    mcp_servers: Optional[List[str]] = None,
    n8n_workflows: Optional[List[str]] = None,
    n8n_webhook_url: Optional[str] = None,
    n8n_workflow_policies: Optional[Dict[str, Any]] = None,
) -> None:
    repo.store_tenant_credential(
        tenant_id=tenant_id,
        provider="openrouter",
        raw_api_key="sk-or-v1-stage3c1-offline-test-secret",
    )
    repo.upsert_model_config(
        tenant_id,
        {
            "model_id": model_id,
            "credential_mode": "TENANT",
            "enabled": True,
        },
    )
    vc: Dict[str, Any] = {}
    if enabled_tools is not None:
        vc["enabled_tools"] = enabled_tools
    if mcp_servers is not None:
        vc["mcp_servers"] = mcp_servers
    if n8n_workflows is not None:
        vc["n8n_workflows"] = n8n_workflows
    if n8n_webhook_url is not None:
        vc["n8n_webhook_url"] = n8n_webhook_url
    if n8n_workflow_policies is not None:
        vc["n8n_workflow_policies"] = n8n_workflow_policies

    repo.upsert_agent(
        tenant_id,
        {
            "agent_id": agent_id,
            "name": f"Agent {agent_id}",
            "model_id": model_id,
            "credential_mode": "TENANT",
            "system_prompt": "You are a helpful Nexus text assistant.",
            "enabled": enabled,
            "revoked": revoked,
            "voice_config": vc,
        },
    )


def _build_test_app(
    repo: PostgresModelRepository,
    openrouter_handler: Any,
    *,
    mcp_bridge: Optional[MCPToolBridge] = None,
    n8n_bridge: Optional[N8NWorkflowBridge] = None,
    strict_mode: bool = True,
    execution_mode: ExecutionMode = ExecutionMode.LIVE_ONLY,
) -> TestClient:
    or_adapter = OpenRouterAdapter(http_transport=httpx.MockTransport(openrouter_handler))
    mm = ModelManager(
        persistence=repo,
        pricing_catalogue=PricingCatalogue(),
        execution_mode=execution_mode,
        require_persistence=True,
        allow_direct_provider_fallback=False,
        register_default_openrouter=True,
    )
    mm.register_adapter(ProviderType.OPENROUTER, or_adapter)
    assert "openai/gpt-4o-mini" in mm.catalog
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo.authenticator = auth
    deps = ControlPlaneDependencies(
        authenticator=auth,
        model_repo=repo,
        control_store=repo,
        model_manager=mm,
        mcp_bridge=mcp_bridge,
        n8n_bridge=n8n_bridge,
        strict_mode=strict_mode,
        require_livekit_dispatch=False,
    )
    app = create_control_plane_app(deps)
    return TestClient(app)


def test_01_02_03_04_05_11_authenticated_multiturn_openrouter_history_and_usage(isolated_3c1_db):
    repo = _make_repo(isolated_3c1_db)
    tenant_id = _uid("tenant-3c1-a")
    agent_id = _uid("agent-3c1-a")
    _setup_tenant_agent(repo, tenant_id=tenant_id, agent_id=agent_id)

    seen_requests: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_requests.append(body)
        turn_num = len(seen_requests)
        last_user = [m["content"] for m in body["messages"] if m["role"] == "user"][-1]
        return httpx.Response(
            200,
            json={
                "id": f"or-resp-{turn_num}",
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": f"Reply #{turn_num} to: {last_user}",
                        },
                    }
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            },
        )

    client = _build_test_app(repo, handler)
    tok = _make_token(tenant_id=tenant_id)
    headers = {"Authorization": f"Bearer {tok}"}

    # Start text session (no LiveKit/voice required)
    r_start = client.post("/api/v1/text/sessions", json={"agent_id": agent_id}, headers=headers)
    assert r_start.status_code == 200, r_start.text
    sess = r_start.json()["session"]
    session_id = sess["session_id"]
    assert sess["tenant_id"] == tenant_id
    assert sess["agent_id"] == agent_id
    assert sess["model_id"] == "openai/gpt-4o-mini"
    assert sess["channel"] == "text"

    # Turn 1 with idempotency_key
    r_t1 = client.post(
        f"/api/v1/text/sessions/{session_id}/messages",
        json={"message": "Hello Nexus, my email is alice@example.com", "idempotency_key": "idem-t1"},
        headers=headers,
    )
    assert r_t1.status_code == 200, r_t1.text
    d1 = r_t1.json()
    assert d1["status"] == "COMPLETED"
    assert "[REDACTED_EMAIL]" in d1["reply"]
    assert "alice@example.com" not in d1["reply"]
    assert d1["usage"]["total_tokens"] == 30

    # Idempotent retry of Turn 1 does not re-invoke OpenRouter
    r_t1_retry = client.post(
        f"/api/v1/text/sessions/{session_id}/messages",
        json={"message": "Hello Nexus, my email is alice@example.com", "idempotency_key": "idem-t1"},
        headers=headers,
    )
    assert r_t1_retry.status_code == 200
    assert r_t1_retry.json().get("deduplicated") is True
    assert len(seen_requests) == 1

    # Turn 2 verifies persistent multi-turn context is sent to OpenRouter
    r_t2 = client.post(
        f"/api/v1/text/sessions/{session_id}/messages",
        json={"message": "What did I just say?", "idempotency_key": "idem-t2"},
        headers=headers,
    )
    assert r_t2.status_code == 200, r_t2.text
    assert len(seen_requests) == 2
    roles_sent = [m["role"] for m in seen_requests[1]["messages"]]
    assert roles_sent == ["system", "user", "assistant", "user"]

    # Retrieve history
    r_hist = client.get(f"/api/v1/text/sessions/{session_id}/history", headers=headers)
    assert r_hist.status_code == 200
    turns = r_hist.json()["turns"]
    assert [t["role"] for t in turns] == ["user", "assistant", "user", "assistant"]

    # Usage accounting persisted
    usage_rows = repo.query_tenant_usage(tenant_id)
    assert len(usage_rows) == 2

    # End session cleanly
    r_end = client.post(f"/api/v1/text/sessions/{session_id}/end", json={"reason": "DONE"}, headers=headers)
    assert r_end.status_code == 200
    assert r_end.json()["status"] == "ended"


def test_06_mcp_tool_discovery_and_authorized_execution(isolated_3c1_db):
    repo = _make_repo(isolated_3c1_db)
    tenant_id = _uid("tenant-3c1-mcp")
    agent_id = _uid("agent-3c1-mcp")

    registry = TenantScopedMCPRegistry()
    mcp_calls: List[Dict[str, Any]] = []

    async def _lookup_order(order_id: str = "") -> Dict[str, Any]:
        mcp_calls.append({"order_id": order_id})
        return {"order_id": order_id, "state": "SHIPPED"}

    registry.register_server_tools(
        tenant_id=tenant_id,
        server_id="srv-orders",
        tools={
            "lookup_order": {
                "description": "Lookup an order status",
                "risk_level": "read_only",
                "input_schema": {"type": "object", "properties": {"order_id": {"type": "string"}}},
                "handler": _lookup_order,
            },
            "secret_admin_tool": {
                "description": "Not enabled on agent",
                "risk_level": "low",
                "input_schema": {"type": "object", "properties": {}},
                "handler": lambda **kw: {"ok": True},
            },
        },
    )
    mcp_bridge = MCPToolBridge(enabled_tools=["lookup_order"], registry=registry, strict_mode=True)

    _setup_tenant_agent(
        repo,
        tenant_id=tenant_id,
        agent_id=agent_id,
        enabled_tools=["lookup_order"],
        mcp_servers=["srv-orders"],
    )

    call_idx = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        body = json.loads(request.content.decode("utf-8"))
        # Only authorized tool is exposed in tools list
        tool_names = [t["function"]["name"] for t in body.get("tools", [])]
        assert tool_names == ["lookup_order"]

        if call_idx == 1:
            return httpx.Response(
                200,
                json={
                    "id": "or-mcp-1",
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "tc-mcp-1",
                                        "type": "function",
                                        "function": {"name": "lookup_order", "arguments": '{"order_id": "ORD-42"}'},
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 15, "completion_tokens": 8, "total_tokens": 23},
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "or-mcp-2",
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "Order ORD-42 is SHIPPED."},
                    }
                ],
                "usage": {"prompt_tokens": 25, "completion_tokens": 8, "total_tokens": 33},
            },
        )

    client = _build_test_app(repo, handler, mcp_bridge=mcp_bridge)
    tok = _make_token(tenant_id=tenant_id)
    headers = {"Authorization": f"Bearer {tok}"}

    sid = client.post("/api/v1/text/sessions", json={"agent_id": agent_id}, headers=headers).json()["session"]["session_id"]
    r_msg = client.post(
        f"/api/v1/text/sessions/{sid}/messages",
        json={"message": "Check order ORD-42"},
        headers=headers,
    )
    assert r_msg.status_code == 200, r_msg.text
    data = r_msg.json()
    assert data["status"] == "COMPLETED"
    assert data["reply"] == "Order ORD-42 is SHIPPED."
    assert data["tool_results"][0]["status"] == "COMMITTED", data["tool_results"]
    assert data["tool_results"][0].get("result", {}).get("data", {}).get("state") == "SHIPPED", data["tool_results"]
    assert len(mcp_calls) == 1
    assert mcp_calls[0]["order_id"] == "ORD-42"


def test_07_n8n_workflow_execution_and_approval_enforcement(isolated_3c1_db):
    repo = _make_repo(isolated_3c1_db)
    tenant_id = _uid("tenant-3c1-n8n")
    agent_id = _uid("agent-3c1-n8n")
    webhook_url = "https://n8n.example.com/webhook/agent"

    n8n_dispatches: List[Dict[str, Any]] = []

    def fake_n8n_http(req: Any, timeout: float) -> bytes:
        n8n_dispatches.append(json.loads(req.data.decode("utf-8")))
        return json.dumps({"ok": True, "workflow_status": "EXECUTED"}).encode("utf-8")

    n8n_bridge = N8NWorkflowBridge(
        webhook_url=webhook_url,
        mock_mode=False,
        strict_mode=True,
        signing_secret=N8N_SECRET,
        dns_resolver=lambda host: ["93.184.216.34"],
        http_transport=fake_n8n_http,
    )

    _setup_tenant_agent(
        repo,
        tenant_id=tenant_id,
        agent_id=agent_id,
        n8n_workflows=["notify_crm", "refund_customer"],
        n8n_webhook_url=webhook_url,
        n8n_workflow_policies={
            "notify_crm": {"enabled": True, "risk_level": "low", "requires_human_approval": False},
            "refund_customer": {"enabled": True, "risk_level": "destructive_financial", "requires_human_approval": True},
        },
    )

    tc_low_id = _uid("tc-n8n-low")
    tc_high_id = _uid("tc-n8n-high")
    step = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal step
        step += 1
        body = json.loads(request.content.decode("utf-8"))
        if step == 1:
            return httpx.Response(
                200,
                json={
                    "id": "or-n8n-1",
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": tc_low_id,
                                        "type": "function",
                                        "function": {"name": "n8n:notify_crm", "arguments": '{"ticket": "T-1"}'},
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                },
            )
        if step == 2:
            return httpx.Response(
                200,
                json={
                    "id": "or-n8n-2",
                    "model": body["model"],
                    "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "CRM notified."}}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16},
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "or-n8n-3",
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": tc_high_id,
                                    "type": "function",
                                    "function": {"name": "n8n:refund_customer", "arguments": '{"amount": 500}'},
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    client = _build_test_app(repo, handler, n8n_bridge=n8n_bridge)
    tok = _make_token(tenant_id=tenant_id)
    headers = {"Authorization": f"Bearer {tok}"}

    sid = client.post("/api/v1/text/sessions", json={"agent_id": agent_id}, headers=headers).json()["session"]["session_id"]

    # Low-risk n8n workflow executes immediately
    r1 = client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "Notify CRM"}, headers=headers)
    assert r1.status_code == 200, r1.text
    assert r1.json()["status"] == "COMPLETED"
    assert r1.json()["reply"] == "CRM notified."
    assert r1.json()["tool_results"][0]["status"] == "COMMITTED", r1.json()["tool_results"]
    assert len(n8n_dispatches) == 1

    # High-risk n8n workflow halts for human approval (never executes without approval)
    r2 = client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "Refund $500"}, headers=headers)
    assert r2.status_code == 200, r2.text
    d2 = r2.json()
    assert d2["status"] == "WAITING_HUMAN_APPROVAL"
    assert len(d2["pending_approvals"]) == 1
    assert d2["pending_approvals"][0]["tool_execution_id"] == tc_high_id
    assert len(n8n_dispatches) == 1  # Not dispatched yet!

    # Approve via existing /api/v1/tools/{id}/approve endpoint (distinct approver for separation of duties)
    approver_tok = _make_token(tenant_id=tenant_id, principal_id="approver-3c1")
    r_app = client.post(
        f"/api/v1/tools/{tc_high_id}/approve",
        json={"expected_tool_name": "refund_customer", "expected_arguments": {"amount": 500}},
        headers={"Authorization": f"Bearer {approver_tok}"},
    )
    assert r_app.status_code == 200, r_app.text
    assert r_app.json()["status"] == "approved"


def test_08_09_cross_tenant_spoofing_and_disabled_revoked_agent_rejection(isolated_3c1_db):
    repo = _make_repo(isolated_3c1_db)
    tenant_a = _uid("tenant-3c1-ta")
    tenant_b = _uid("tenant-3c1-tb")
    agent_a = _uid("agent-3c1-ta")
    agent_disabled = _uid("agent-3c1-dis")
    agent_revoked = _uid("agent-3c1-rev")

    _setup_tenant_agent(repo, tenant_id=tenant_a, agent_id=agent_a, enabled=True, revoked=False)
    _setup_tenant_agent(repo, tenant_id=tenant_a, agent_id=agent_disabled, enabled=False, revoked=False)
    _setup_tenant_agent(repo, tenant_id=tenant_a, agent_id=agent_revoked, enabled=True, revoked=False)
    repo.revoke_agent(tenant_a, agent_revoked)

    client = _build_test_app(
        repo,
        lambda req: httpx.Response(200, json={"id": "x", "choices": [{"message": {"role": "assistant", "content": "ok"}}]}),
    )
    tok_a = _make_token(tenant_id=tenant_a)
    tok_b = _make_token(tenant_id=tenant_b)

    # Request-body tenant spoofing rejected
    r_spoof = client.post(
        "/api/v1/text/sessions",
        json={"agent_id": agent_a, "tenant_id": tenant_b},
        headers={"Authorization": f"Bearer {tok_a}"},
    )
    assert r_spoof.status_code == 403

    # Disabled & revoked agents rejected
    assert client.post("/api/v1/text/sessions", json={"agent_id": agent_disabled}, headers={"Authorization": f"Bearer {tok_a}"}).status_code == 403
    assert client.post("/api/v1/text/sessions", json={"agent_id": agent_revoked}, headers={"Authorization": f"Bearer {tok_a}"}).status_code == 403

    # Start valid session for tenant A, then test cross-tenant access from tenant B
    sid = client.post("/api/v1/text/sessions", json={"agent_id": agent_a}, headers={"Authorization": f"Bearer {tok_a}"}).json()["session"]["session_id"]
    assert client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "hi"}, headers={"Authorization": f"Bearer {tok_b}"}).status_code == 404
    assert client.get(f"/api/v1/text/sessions/{sid}/history", headers={"Authorization": f"Bearer {tok_b}"}).status_code == 404

    # Revoking active agent mid-session blocks subsequent turns
    repo.revoke_agent(tenant_a, agent_a)
    r_after_revoke = client.post(
        f"/api/v1/text/sessions/{sid}/messages",
        json={"message": "still alive?"},
        headers={"Authorization": f"Bearer {tok_a}"},
    )
    assert r_after_revoke.status_code == 403


def test_10_12_provider_failure_and_no_mock_fallback_in_strict_mode(isolated_3c1_db):
    repo = _make_repo(isolated_3c1_db)
    tenant_id = _uid("tenant-3c1-fail")
    agent_id = _uid("agent-3c1-fail")
    _setup_tenant_agent(repo, tenant_id=tenant_id, agent_id=agent_id)

    client = _build_test_app(
        repo,
        lambda req: httpx.Response(503, json={"error": {"message": "upstream overloaded"}}),
        strict_mode=True,
        execution_mode=ExecutionMode.LIVE_ONLY,
    )
    tok = _make_token(tenant_id=tenant_id)
    headers = {"Authorization": f"Bearer {tok}"}

    sid = client.post("/api/v1/text/sessions", json={"agent_id": agent_id}, headers=headers).json()["session"]["session_id"]
    r_fail = client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "hello"}, headers=headers)
    assert r_fail.status_code == 502
    detail = r_fail.json()["detail"]
    assert detail["error_code"] == "ERR_MODEL_EXECUTION_FAILED"
    assert "sk-or-v1" not in json.dumps(detail)


def test_13_performance_multiturn_latency(isolated_3c1_db):
    repo = _make_repo(isolated_3c1_db)
    tenant_id = _uid("tenant-3c1-perf")
    agent_id = _uid("agent-3c1-perf")
    _setup_tenant_agent(repo, tenant_id=tenant_id, agent_id=agent_id)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "id": "or-perf",
                "model": body["model"],
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            },
        )

    client = _build_test_app(repo, handler)
    tok = _make_token(tenant_id=tenant_id)
    headers = {"Authorization": f"Bearer {tok}"}

    sid = client.post("/api/v1/text/sessions", json={"agent_id": agent_id}, headers=headers).json()["session"]["session_id"]

    t0 = time.perf_counter()
    timings: List[Dict[str, float]] = []
    for i in range(5):
        r = client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": f"turn {i}"}, headers=headers)
        assert r.status_code == 200
        timings.append(r.json()["timings_ms"])
    total_wall_ms = (time.perf_counter() - t0) * 1000.0
    avg_total = sum(t["total_ms"] for t in timings) / len(timings)
    avg_db = sum(t["db_ms"] for t in timings) / len(timings)
    avg_model = sum(t["model_ms"] for t in timings) / len(timings)
    print(f"\n[PERF] 5 turns wall={total_wall_ms:.2f}ms avg_turn={avg_total:.2f}ms avg_db={avg_db:.2f}ms avg_model={avg_model:.2f}ms")
    assert avg_total < 2000.0
