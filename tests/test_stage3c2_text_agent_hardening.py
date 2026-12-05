"""
Stage 3C.2: Text-Agent Production Hardening Tests (Offline)
Runs against isolated PostgreSQL test DB `nexus_step2e_test` (never touches `nexus_telephony`).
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

from src.core.auth import (
    DEFAULT_AUDIENCE,
    DEFAULT_ISSUER,
    InMemoryJTIRevocationStore,
    PrincipalAuthenticator,
)
from src.core.model_adapters import OpenRouterAdapter
from src.core.model_manager import ExecutionMode, ModelManager, ProviderType
from src.core.model_persistence import PostgresModelRepository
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

SIGNING_KEY = "stage3c2-test-signing-key-at-least-32-bytes-long!"
N8N_SECRET = "stage3c2-n8n-webhook-secret-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3c2_db():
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


def _make_token(*, tenant_id: str, principal_id: str = "user-3c2") -> str:
    now = int(time.time())
    payload = {
        "sub": principal_id,
        "tenant_id": tenant_id,
        "permissions": [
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


def _setup_agent(
    repo: PostgresModelRepository,
    *,
    tenant_id: str,
    agent_id: str,
    n8n_workflows: Optional[List[str]] = None,
    n8n_webhook_url: Optional[str] = None,
    n8n_workflow_policies: Optional[Dict[str, Any]] = None,
) -> None:
    repo.store_tenant_credential(
        tenant_id=tenant_id,
        provider="openrouter",
        raw_api_key="sk-or-v1-stage3c2-offline-test-secret",
    )
    repo.upsert_model_config(
        tenant_id,
        {"model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True},
    )
    vc: Dict[str, Any] = {}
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
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "You are a hardened Nexus text assistant.",
            "enabled": True,
            "voice_config": vc,
        },
    )


def _make_mm(repo: PostgresModelRepository, handler: Any) -> ModelManager:
    or_adapter = OpenRouterAdapter(http_transport=httpx.MockTransport(handler))
    mm = ModelManager(
        persistence=repo,
        pricing_catalogue=PricingCatalogue(),
        execution_mode=ExecutionMode.LIVE_ONLY,
        require_persistence=True,
        allow_direct_provider_fallback=False,
        register_default_openrouter=True,
    )
    mm.register_adapter(ProviderType.OPENROUTER, or_adapter)
    return mm


@pytest.mark.asyncio
async def test_01_concurrent_messages_serialized_without_interleaving(isolated_3c2_db):
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = _make_repo(isolated_3c2_db, auth=auth)
    tenant_id = _uid("tenant-3c2-conc")
    agent_id = _uid("agent-3c2-conc")
    session_id = _uid("sess-3c2-conc")
    _setup_agent(repo, tenant_id=tenant_id, agent_id=agent_id)
    repo.reserve_agent_session(
        session_id=session_id,
        tenant_id=tenant_id,
        agent_id=agent_id,
        worker_id="text-control-plane",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        last_user = [m["content"] for m in body["messages"] if m["role"] == "user"][-1]
        return httpx.Response(
            200,
            json={
                "id": f"or-conc-{uuid.uuid4().hex[:6]}",
                "model": body["model"],
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": f"Ack: {last_user}"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    mm = _make_mm(repo, handler)
    tok = _make_token(tenant_id=tenant_id)

    res_a, res_b = await asyncio.gather(
        execute_text_agent_turn(
            tenant_id=tenant_id,
            session_id=session_id,
            user_message="Message A",
            actor_id="user-3c2",
            raw_token=tok,
            model_repo=repo,
            model_manager=mm,
            strict_mode=True,
        ),
        execute_text_agent_turn(
            tenant_id=tenant_id,
            session_id=session_id,
            user_message="Message B",
            actor_id="user-3c2",
            raw_token=tok,
            model_repo=repo,
            model_manager=mm,
            strict_mode=True,
        ),
    )
    assert res_a["status"] == "COMPLETED"
    assert res_b["status"] == "COMPLETED"

    hist = repo.get_voice_session_history(tenant_id=tenant_id, session_id=session_id)
    roles = [t["role"] for t in hist["turns"]]
    # Strictly serialized: never [user, user, assistant, assistant]
    assert roles == ["user", "assistant", "user", "assistant"]


def test_02_duplicate_approval_turn_replay_returns_original_result(isolated_3c2_db):
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = _make_repo(isolated_3c2_db, auth=auth)
    tenant_id = _uid("tenant-3c2-dup")
    agent_id = _uid("agent-3c2-dup")
    webhook_url = "https://n8n.example.com/webhook/agent"

    n8n_bridge = N8NWorkflowBridge(
        webhook_url=webhook_url,
        mock_mode=False,
        strict_mode=True,
        signing_secret=N8N_SECRET,
        dns_resolver=lambda host: ["93.184.216.34"],
        http_transport=lambda req, t: b'{"ok": true}',
    )
    _setup_agent(
        repo,
        tenant_id=tenant_id,
        agent_id=agent_id,
        n8n_workflows=["refund_customer"],
        n8n_webhook_url=webhook_url,
        n8n_workflow_policies={
            "refund_customer": {"enabled": True, "risk_level": "destructive_financial", "requires_human_approval": True}
        },
    )

    or_calls = 0
    tc_id = _uid("tc-dup")

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal or_calls
        or_calls += 1
        body = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "id": "or-dup-1",
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "Approval needed.",
                            "tool_calls": [
                                {"id": tc_id, "type": "function", "function": {"name": "n8n:refund_customer", "arguments": '{"amount": 99}'}}
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
            },
        )

    mm = _make_mm(repo, handler)
    deps = ControlPlaneDependencies(
        authenticator=auth,
        model_repo=repo,
        control_store=repo,
        model_manager=mm,
        n8n_bridge=n8n_bridge,
        strict_mode=True,
        require_livekit_dispatch=False,
    )
    client = TestClient(create_control_plane_app(deps))
    tok = _make_token(tenant_id=tenant_id)
    headers = {"Authorization": f"Bearer {tok}"}

    sid = client.post("/api/v1/text/sessions", json={"agent_id": agent_id}, headers=headers).json()["session"]["session_id"]

    r1 = client.post(
        f"/api/v1/text/sessions/{sid}/messages",
        json={"message": "Refund $99", "idempotency_key": "dup-app-1"},
        headers=headers,
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["status"] == "WAITING_HUMAN_APPROVAL"
    assert d1["usage"]["cost_usd"] > 0

    r2 = client.post(
        f"/api/v1/text/sessions/{sid}/messages",
        json={"message": "Refund $99", "idempotency_key": "dup-app-1"},
        headers=headers,
    )
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2.get("deduplicated") is True
    assert d2["status"] == "WAITING_HUMAN_APPROVAL"
    assert len(d2["pending_approvals"]) == 1
    assert d2["usage"]["cost_usd"] == d1["usage"]["cost_usd"]
    assert or_calls == 1


@pytest.mark.asyncio
async def test_03_mid_turn_agent_revocation_blocks_assistant_persistence(isolated_3c2_db):
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = _make_repo(isolated_3c2_db, auth=auth)
    tenant_id = _uid("tenant-3c2-rev")
    agent_id = _uid("agent-3c2-rev")
    session_id = _uid("sess-3c2-rev")
    _setup_agent(repo, tenant_id=tenant_id, agent_id=agent_id)
    repo.reserve_agent_session(
        session_id=session_id,
        tenant_id=tenant_id,
        agent_id=agent_id,
        worker_id="text-control-plane",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        # Simulate admin revoking agent while model call is in flight
        repo.revoke_agent(tenant_id, agent_id)
        body = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "id": "or-rev-1",
                "model": body["model"],
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "Should not persist"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    mm = _make_mm(repo, handler)
    tok = _make_token(tenant_id=tenant_id)
    with pytest.raises(TextAgentError) as exc_info:
        await execute_text_agent_turn(
            tenant_id=tenant_id,
            session_id=session_id,
            user_message="Hello",
            actor_id="user-3c2",
            raw_token=tok,
            model_repo=repo,
            model_manager=mm,
            strict_mode=True,
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.error_code == "ERR_AGENT_UNAUTHORIZED"

    hist = repo.get_voice_session_history(tenant_id=tenant_id, session_id=session_id)
    assert [t["role"] for t in hist["turns"]] == ["user"]


def test_04_05_06_tool_timeout_preserves_unknown_and_missing_usage_fails_closed(isolated_3c2_db):
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = _make_repo(isolated_3c2_db, auth=auth)
    tenant_id = _uid("tenant-3c2-unk")
    agent_id = _uid("agent-3c2-unk")
    webhook_url = "https://n8n.example.com/webhook/agent"

    def timeout_n8n(req: Any, timeout: float) -> bytes:
        raise TimeoutError("n8n socket timed out")

    n8n_bridge = N8NWorkflowBridge(
        webhook_url=webhook_url,
        mock_mode=False,
        strict_mode=True,
        max_retries=0,
        signing_secret=N8N_SECRET,
        dns_resolver=lambda host: ["93.184.216.34"],
        http_transport=timeout_n8n,
    )
    _setup_agent(
        repo,
        tenant_id=tenant_id,
        agent_id=agent_id,
        n8n_workflows=["notify_crm"],
        n8n_webhook_url=webhook_url,
        n8n_workflow_policies={"notify_crm": {"enabled": True, "risk_level": "low", "requires_human_approval": False}},
    )

    mode = "timeout"
    tc_id = _uid("tc-unk")

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if mode == "missing_usage":
            return httpx.Response(
                200,
                json={
                    "id": "or-nousage",
                    "model": body["model"],
                    "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "hi"}}],
                },
            )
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
                            "tool_calls": [{"id": tc_id, "type": "function", "function": {"name": "n8n:notify_crm", "arguments": "{}"}}],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    mm = _make_mm(repo, handler)
    deps = ControlPlaneDependencies(
        authenticator=auth,
        model_repo=repo,
        control_store=repo,
        model_manager=mm,
        n8n_bridge=n8n_bridge,
        strict_mode=True,
        require_livekit_dispatch=False,
    )
    client = TestClient(create_control_plane_app(deps))
    tok = _make_token(tenant_id=tenant_id)
    headers = {"Authorization": f"Bearer {tok}"}
    sid = client.post("/api/v1/text/sessions", json={"agent_id": agent_id}, headers=headers).json()["session"]["session_id"]

    # Tool timeout preserves UNKNOWN outcome
    r_unk = client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "Notify CRM"}, headers=headers)
    assert r_unk.status_code == 200, r_unk.text
    d_unk = r_unk.json()
    assert d_unk["status"] == "UNKNOWN_RECONCILIATION_REQUIRED"
    assert d_unk["tool_results"][0]["status"] == "UNKNOWN"
    assert d_unk["tool_results"][0]["reconciliation_required"] is True
    assert mm.tool_audit_log[-1]["actor_id"] == "user-3c2"
    assert mm.tool_audit_log[-1]["tenant_id"] == tenant_id
    assert mm.tool_audit_log[-1]["agent_id"] == agent_id
    assert mm.tool_audit_log[-1]["session_id"] == sid

    # Missing usage fails closed in strict mode and records no zero-cost usage row
    mode = "missing_usage"
    before_usage = len(repo.query_tenant_usage(tenant_id))
    r_nu = client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "Hello"}, headers=headers)
    assert r_nu.status_code == 502
    assert r_nu.json()["detail"]["error_code"] in ("ERR_USAGE_UNAVAILABLE", "ERR_MODEL_EXECUTION_FAILED")
    assert len(repo.query_tenant_usage(tenant_id)) == before_usage

    # Ambiguous provider timeout returns 504 ERR_MODEL_TIMEOUT_AMBIGUOUS (distinct from 502)
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("upstream read timeout", request=request)

    mm.register_adapter(ProviderType.OPENROUTER, OpenRouterAdapter(http_transport=httpx.MockTransport(timeout_handler)))
    r_to = client.post(f"/api/v1/text/sessions/{sid}/messages", json={"message": "Timeout check"}, headers=headers)
    assert r_to.status_code == 504
    assert r_to.json()["detail"]["error_code"] == "ERR_MODEL_TIMEOUT_AMBIGUOUS"
    assert len(repo.query_tenant_usage(tenant_id)) == before_usage
