"""
Stage 3D.1: Text-Agent Operational Readiness Tests (Offline)
Runs against isolated PostgreSQL test DB `nexus_step2e_test` (never touches `nexus_telephony`).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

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
from src.core.observability import GLOBAL_METRICS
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

SIGNING_KEY = "stage3d1-test-signing-key-at-least-32-bytes!"
N8N_SECRET = "stage3d1-n8n-webhook-secret-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d1_db():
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


def _make_token(tenant_id: str, principal_id: str = "user-3d1") -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": principal_id,
            "tenant_id": tenant_id,
            "permissions": ["agent:read", "agent:write", "tool:execute", "tool:read"],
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
        raw_api_key="sk-or-v1-stage3d1-offline-secret",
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
            "system_prompt": "You are an operational readiness test assistant.",
            "enabled": True,
            "voice_config": vc,
        },
    )


def _make_mm(repo: PostgresModelRepository, handler: Any) -> ModelManager:
    mm = ModelManager(
        persistence=repo,
        pricing_catalogue=PricingCatalogue(),
        execution_mode=ExecutionMode.LIVE_ONLY,
        require_persistence=True,
        allow_direct_provider_fallback=False,
        register_default_openrouter=True,
    )
    mm.register_adapter(ProviderType.OPENROUTER, OpenRouterAdapter(http_transport=httpx.MockTransport(handler)))
    return mm


@pytest.mark.asyncio
async def test_01_cancel_while_waiting_for_advisory_lock_closes_connection_and_subsequent_acquires(isolated_3d1_db):
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = _make_repo(isolated_3d1_db, auth=auth)
    tenant_id = _uid("tenant-3d1-wait")
    agent_id = _uid("agent-3d1-wait")
    session_id = _uid("sess-3d1-wait")
    _setup_agent(repo, tenant_id=tenant_id, agent_id=agent_id)
    repo.reserve_agent_session(session_id=session_id, tenant_id=tenant_id, agent_id=agent_id, worker_id="text-control-plane")
    tok = _make_token(tenant_id)

    def ok_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "id": "or-wait",
                "model": body["model"],
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            },
        )

    mm = _make_mm(repo, ok_handler)

    # Hold the PostgreSQL advisory lock externally to force Task 2 to block waiting on pg_advisory_lock
    held_conn = repo.acquire_session_turn_lock(tenant_id=tenant_id, session_id=session_id)
    captured_holders: List[Dict[str, Any]] = []
    orig_acquire = repo.acquire_session_turn_lock

    def _wrapped_acquire(**kwargs):
        if "conn_holder" in kwargs:
            captured_holders.append(kwargs["conn_holder"])
        return orig_acquire(**kwargs)

    repo.acquire_session_turn_lock = _wrapped_acquire  # type: ignore[method-assign]

    wait_task = asyncio.create_task(
        execute_text_agent_turn(
            tenant_id=tenant_id,
            session_id=session_id,
            user_message="Waiting turn",
            actor_id="user-3d1",
            raw_token=tok,
            model_repo=repo,
            model_manager=mm,
            strict_mode=True,
        )
    )
    # Wait deterministically until conn_holder has recorded the waiting psycopg connection
    # and the pg_advisory_lock query is active on the server
    for _ in range(200):
        if captured_holders and "conn" in captured_holders[0]:
            break
        await asyncio.sleep(0.01)
    assert captured_holders and "conn" in captured_holders[0], "conn_holder was not populated"
    await asyncio.sleep(0.05)

    wait_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await wait_task

    # Verify the cancelled waiter's dedicated connection was closed
    assert captured_holders[0]["conn"].closed is True

    # Release external lock and verify subsequent request acquires cleanly
    repo.release_session_turn_lock(held_conn, tenant_id=tenant_id, session_id=session_id)
    res = await execute_text_agent_turn(
        tenant_id=tenant_id,
        session_id=session_id,
        user_message="After cancel",
        actor_id="user-3d1",
        raw_token=tok,
        model_repo=repo,
        model_manager=mm,
        strict_mode=True,
    )
    assert res["status"] == "COMPLETED"


@pytest.mark.asyncio
async def test_02_03_04_cancel_and_timeout_during_execution_release_lock_without_fabricated_reply(isolated_3d1_db):
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = _make_repo(isolated_3d1_db, auth=auth)
    tenant_id = _uid("tenant-3d1-exec")
    agent_id = _uid("agent-3d1-exec")
    session_id = _uid("sess-3d1-exec")
    webhook_url = "https://n8n.example.com/webhook/agent"
    _setup_agent(
        repo,
        tenant_id=tenant_id,
        agent_id=agent_id,
        n8n_workflows=["notify_crm"],
        n8n_webhook_url=webhook_url,
        n8n_workflow_policies={"notify_crm": {"enabled": True, "risk_level": "low", "requires_human_approval": False}},
    )
    repo.reserve_agent_session(session_id=session_id, tenant_id=tenant_id, agent_id=agent_id, worker_id="text-control-plane")
    tok = _make_token(tenant_id)

    in_model_event = asyncio.Event()
    mode = "hang_model"

    async def _slow_execute(req):
        if mode == "hang_model":
            in_model_event.set()
            await asyncio.sleep(10.0)
        raise AssertionError("unused")

    mm = _make_mm(repo, lambda r: httpx.Response(200, json={"id": "x", "choices": [{"message": {"role": "assistant", "content": "ok"}}], "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}}))
    orig_exec = mm.execute_chat_with_fallback
    mm.execute_chat_with_fallback = _slow_execute  # type: ignore[method-assign]

    # 1. Cancel after acquiring lock (during model execution)
    t_cancel = asyncio.create_task(
        execute_text_agent_turn(
            tenant_id=tenant_id,
            session_id=session_id,
            user_message="Cancel mid-model",
            actor_id="user-3d1",
            raw_token=tok,
            model_repo=repo,
            model_manager=mm,
            strict_mode=True,
        )
    )
    await in_model_event.wait()
    t_cancel.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_cancel

    # 2. Bounded turn_timeout_sec triggers 504 ERR_TURN_TIMEOUT_AMBIGUOUS and releases lock
    in_model_event.clear()
    with pytest.raises(TextAgentError) as exc_to:
        await execute_text_agent_turn(
            tenant_id=tenant_id,
            session_id=session_id,
            user_message="Timeout mid-model",
            actor_id="user-3d1",
            raw_token=tok,
            model_repo=repo,
            model_manager=mm,
            strict_mode=True,
            turn_timeout_sec=0.05,
        )
    assert exc_to.value.status_code == 504
    assert exc_to.value.error_code == "ERR_TURN_TIMEOUT_AMBIGUOUS"

    # No fabricated assistant turn was persisted
    hist = repo.get_voice_session_history(tenant_id=tenant_id, session_id=session_id)
    assert all(t["role"] != "assistant" for t in hist["turns"])

    # 3. Tool timeout releases lock and subsequent turn succeeds
    mm.execute_chat_with_fallback = orig_exec  # type: ignore[method-assign]
    tc_id = _uid("tc-3d1-to")
    step = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal step
        step += 1
        body = json.loads(request.content.decode("utf-8"))
        if step == 1:
            return httpx.Response(
                200,
                json={
                    "id": "or-to-1",
                    "model": body["model"],
                    "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {"role": "assistant", "content": "", "tool_calls": [{"id": tc_id, "type": "function", "function": {"name": "n8n:notify_crm", "arguments": "{}"}}]}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "or-ok-2",
                "model": body["model"],
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "Recovered"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    mm.register_adapter(ProviderType.OPENROUTER, OpenRouterAdapter(http_transport=httpx.MockTransport(handler)))
    n8n_bridge = N8NWorkflowBridge(
        webhook_url=webhook_url,
        mock_mode=False,
        strict_mode=True,
        max_retries=0,
        signing_secret=N8N_SECRET,
        dns_resolver=lambda host: ["93.184.216.34"],
        http_transport=lambda req, t: (_ for _ in ()).throw(TimeoutError("n8n timeout")),
    )
    res_unk = await execute_text_agent_turn(
        tenant_id=tenant_id,
        session_id=session_id,
        user_message="Tool timeout",
        actor_id="user-3d1",
        raw_token=tok,
        model_repo=repo,
        model_manager=mm,
        n8n_bridge=n8n_bridge,
        strict_mode=True,
    )
    assert res_unk["status"] == "UNKNOWN_RECONCILIATION_REQUIRED"

    # Subsequent request acquires lock cleanly
    res_ok = await execute_text_agent_turn(
        tenant_id=tenant_id,
        session_id=session_id,
        user_message="Next turn",
        actor_id="user-3d1",
        raw_token=tok,
        model_repo=repo,
        model_manager=mm,
        strict_mode=True,
    )
    assert res_ok["status"] == "COMPLETED"
    assert res_ok["reply"] == "Recovered"


@pytest.mark.asyncio
async def test_05_06_07_08_isolation_cleanup_failure_termination_and_metrics(isolated_3d1_db):
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = _make_repo(isolated_3d1_db, auth=auth)
    tenant_id = _uid("tenant-3d1-iso")
    agent_id = _uid("agent-3d1-iso")
    sess_a = _uid("sess-3d1-a")
    sess_b = _uid("sess-3d1-b")
    _setup_agent(repo, tenant_id=tenant_id, agent_id=agent_id)
    repo.reserve_agent_session(session_id=sess_a, tenant_id=tenant_id, agent_id=agent_id, worker_id="text-control-plane")
    repo.reserve_agent_session(session_id=sess_b, tenant_id=tenant_id, agent_id=agent_id, worker_id="text-control-plane")
    tok = _make_token(tenant_id)

    def ok_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "id": "or-iso",
                "model": body["model"],
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "fast"}}],
                "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10},
            },
        )

    mm = _make_mm(repo, ok_handler)

    # Hold lock on Session A; Session B must complete immediately without blocking
    held_a = repo.acquire_session_turn_lock(tenant_id=tenant_id, session_id=sess_a)
    try:
        res_b = await execute_text_agent_turn(
            tenant_id=tenant_id,
            session_id=sess_b,
            user_message="Fast on B",
            actor_id="user-3d1",
            raw_token=tok,
            model_repo=repo,
            model_manager=mm,
            strict_mode=True,
            turn_timeout_sec=2.0,
        )
        assert res_b["status"] == "COMPLETED"
    finally:
        repo.release_session_turn_lock(held_a, tenant_id=tenant_id, session_id=sess_a)

    # Cleanup failure is counted in GLOBAL_METRICS without masking result
    orig_release = repo.release_session_turn_lock
    before_fail = GLOBAL_METRICS.text_cleanup_failures_total.values.get((("error_type", "RuntimeError"),), 0.0)

    def _failing_release(conn, *, tenant_id: str, session_id: str) -> None:
        orig_release(conn, tenant_id=tenant_id, session_id=session_id)
        raise RuntimeError("simulated cleanup error sk-or-v1-should-not-leak")

    with patch.object(repo, "release_session_turn_lock", side_effect=_failing_release):
        res_cf = await execute_text_agent_turn(
            tenant_id=tenant_id,
            session_id=sess_b,
            user_message="Cleanup fail test",
            actor_id="user-3d1",
            raw_token=tok,
            model_repo=repo,
            model_manager=mm,
            strict_mode=True,
        )
        assert res_cf["status"] == "COMPLETED"
    after_fail = GLOBAL_METRICS.text_cleanup_failures_total.values.get((("error_type", "RuntimeError"),), 0.0)
    assert after_fail == before_fail + 1.0

    # Concurrent session termination is idempotent & ended session rejects messages
    deps = ControlPlaneDependencies(
        authenticator=auth,
        model_repo=repo,
        control_store=repo,
        model_manager=mm,
        strict_mode=True,
        require_livekit_dispatch=False,
    )
    client = TestClient(create_control_plane_app(deps))
    headers = {"Authorization": f"Bearer {tok}"}

    t1, t2 = await asyncio.gather(
        asyncio.to_thread(lambda: client.post(f"/api/v1/text/sessions/{sess_a}/end", json={"reason": "DONE"}, headers=headers)),
        asyncio.to_thread(lambda: client.post(f"/api/v1/text/sessions/{sess_a}/end", json={"reason": "DONE"}, headers=headers)),
    )
    assert t1.status_code == 200 and t2.status_code == 200
    assert t1.json()["status"] == "ended" and t2.json()["status"] == "ended"

    r_ended = client.post(f"/api/v1/text/sessions/{sess_a}/messages", json={"message": "After end"}, headers=headers)
    assert r_ended.status_code == 409
    assert r_ended.json()["detail"]["error_code"] == "ERR_SESSION_ENDED"

    # Low-cardinality metrics exported without session_id/request_id labels
    prom = GLOBAL_METRICS.export_prometheus_text()
    assert "nexus_text_turns_total" in prom
    assert "nexus_text_turn_duration_seconds" in prom
    assert "nexus_text_lock_wait_duration_seconds" in prom
    assert "nexus_text_cleanup_failures_total" in prom
    assert sess_a not in prom and sess_b not in prom
