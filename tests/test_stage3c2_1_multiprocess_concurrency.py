"""
Stage 3C.2.1: Cross-Process Concurrency Verification (Offline)
Spawns real independent OS processes (`multiprocessing.get_context("spawn")`)
synchronized with `Barrier` against isolated PostgreSQL `nexus_step2e_test`.
"""

from __future__ import annotations

import asyncio
import json
import multiprocessing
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
from src.core.text_agent import TextAgentError, execute_text_agent_turn
from src.tools.mcp_bridge import MCPToolBridge, TenantScopedMCPRegistry
from src.tools.n8n_bridge import N8NWorkflowBridge

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"

SIGNING_KEY = "stage3c21-test-signing-key-at-least-32-bytes!"
N8N_SECRET = "stage3c21-n8n-webhook-secret-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3c21_db():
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


def _make_token(tenant_id: str, principal_id: str = "user-3c21") -> str:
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
    enabled_tools: Optional[List[str]] = None,
    mcp_servers: Optional[List[str]] = None,
    n8n_workflows: Optional[List[str]] = None,
    n8n_webhook_url: Optional[str] = None,
    n8n_workflow_policies: Optional[Dict[str, Any]] = None,
) -> None:
    repo.store_tenant_credential(
        tenant_id=tenant_id,
        provider="openrouter",
        raw_api_key="sk-or-v1-stage3c21-offline-secret",
    )
    repo.upsert_model_config(
        tenant_id,
        {"model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True},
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
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "You are a multiprocess test assistant.",
            "enabled": True,
            "voice_config": vc,
        },
    )


def _child_run_turn(
    db_urls: Dict[str, str],
    tenant_id: str,
    agent_id: str,
    session_id: str,
    message: str,
    idempotency_key: Optional[str],
    token: str,
    mode: str,
    barrier: Any,
    out_queue: Any,
    model_events: Any,
    tool_events: Any,
    fixed_tc_id: Optional[str] = None,
) -> None:
    """Entrypoint for independent spawned OS process."""
    if str(VOICE_AGENT_DIR) not in sys.path:
        sys.path.insert(0, str(VOICE_AGENT_DIR))

    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = _make_repo(db_urls, auth=auth)

    mcp_bridge = None
    n8n_bridge = None

    if mode == "mcp_idem":
        reg = TenantScopedMCPRegistry()

        async def _lookup(order_id: str = "") -> Dict[str, Any]:
            tool_events.put(("mcp", os.getpid(), order_id))
            return {"order_id": order_id, "state": "DELIVERED"}

        reg.register_server_tools(
            tenant_id=tenant_id,
            server_id="srv-mp",
            tools={
                "lookup_order": {
                    "description": "Lookup order",
                    "risk_level": "read_only",
                    "input_schema": {"type": "object", "properties": {"order_id": {"type": "string"}}},
                    "handler": _lookup,
                }
            },
        )
        mcp_bridge = MCPToolBridge(enabled_tools=["lookup_order"], registry=reg, strict_mode=True)
    elif mode == "n8n_approval":
        n8n_bridge = N8NWorkflowBridge(
            webhook_url="https://n8n.example.com/webhook/agent",
            mock_mode=False,
            strict_mode=True,
            signing_secret=N8N_SECRET,
            dns_resolver=lambda host: ["93.184.216.34"],
            http_transport=lambda req, t: tool_events.put(("n8n", os.getpid())) or b'{"ok": true}',
        )

    call_idx = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        t_enter = time.monotonic()
        body = json.loads(request.content.decode("utf-8"))
        last_user = [m["content"] for m in body["messages"] if m["role"] == "user"][-1]

        if mode == "fail_503":
            model_events.put(("fail", os.getpid(), t_enter, time.monotonic()))
            return httpx.Response(503, json={"error": {"message": "upstream 503"}})

        if mode == "mcp_idem" and call_idx == 1:
            t_exit = time.monotonic()
            model_events.put(("mcp_call", os.getpid(), t_enter, t_exit))
            return httpx.Response(
                200,
                json={
                    "id": f"or-mcp-{os.getpid()}",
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
                                        "id": fixed_tc_id,
                                        "type": "function",
                                        "function": {"name": "lookup_order", "arguments": '{"order_id": "ORD-99"}'},
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 15, "completion_tokens": 5, "total_tokens": 20},
                },
            )

        if mode == "n8n_approval":
            t_exit = time.monotonic()
            model_events.put(("n8n_app", os.getpid(), t_enter, t_exit))
            return httpx.Response(
                200,
                json={
                    "id": f"or-app-{os.getpid()}",
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": "Approval required.",
                                "tool_calls": [
                                    {
                                        "id": fixed_tc_id,
                                        "type": "function",
                                        "function": {"name": "n8n:refund_customer", "arguments": '{"amount": 250}'},
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
                },
            )

        # Simulate brief model work in serialized_diff so overlap would be obvious without lock
        if mode == "serialized_diff":
            time.sleep(0.05)
        t_exit = time.monotonic()
        model_events.put(("chat", os.getpid(), t_enter, t_exit))
        return httpx.Response(
            200,
            json={
                "id": f"or-{os.getpid()}-{call_idx}",
                "model": body["model"],
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": f"Reply({os.getpid()}): {last_user}"}}],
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
    mm.register_adapter(ProviderType.OPENROUTER, OpenRouterAdapter(http_transport=httpx.MockTransport(handler)))

    if barrier is not None:
        barrier.wait(timeout=10.0)

    try:
        res = asyncio.run(
            execute_text_agent_turn(
                tenant_id=tenant_id,
                session_id=session_id,
                user_message=message,
                actor_id="user-3c21",
                raw_token=token,
                model_repo=repo,
                model_manager=mm,
                mcp_bridge=mcp_bridge,
                n8n_bridge=n8n_bridge,
                strict_mode=True,
                idempotency_key=idempotency_key,
            )
        )
        out_queue.put({"ok": True, "pid": os.getpid(), "result": res})
    except TextAgentError as exc:
        out_queue.put({"ok": False, "pid": os.getpid(), "error_code": exc.error_code, "status_code": exc.status_code})


def test_01_two_processes_different_messages_serialized_deterministically(isolated_3c21_db):
    repo = _make_repo(isolated_3c21_db)
    tenant_id = _uid("tenant-mp-seq")
    agent_id = _uid("agent-mp-seq")
    session_id = _uid("sess-mp-seq")
    _setup_agent(repo, tenant_id=tenant_id, agent_id=agent_id)
    repo.reserve_agent_session(session_id=session_id, tenant_id=tenant_id, agent_id=agent_id, worker_id="text-control-plane")
    tok = _make_token(tenant_id)

    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    out_q = ctx.Queue()
    model_q = ctx.Queue()
    tool_q = ctx.Queue()

    p1 = ctx.Process(
        target=_child_run_turn,
        args=(isolated_3c21_db, tenant_id, agent_id, session_id, "Message P1", None, tok, "serialized_diff", barrier, out_q, model_q, tool_q),
    )
    p2 = ctx.Process(
        target=_child_run_turn,
        args=(isolated_3c21_db, tenant_id, agent_id, session_id, "Message P2", None, tok, "serialized_diff", barrier, out_q, model_q, tool_q),
    )
    p1.start()
    p2.start()
    p1.join(timeout=20)
    p2.join(timeout=20)
    assert p1.exitcode == 0 and p2.exitcode == 0

    results = [out_q.get(timeout=5), out_q.get(timeout=5)]
    assert all(r["ok"] for r in results), results

    # Verify model intervals across processes did not overlap
    intervals = sorted([model_q.get(timeout=5), model_q.get(timeout=5)], key=lambda x: x[2])
    assert intervals[0][3] <= intervals[1][2], f"Overlapping cross-process model execution: {intervals}"

    hist = repo.get_voice_session_history(tenant_id=tenant_id, session_id=session_id)
    turns = hist["turns"]
    assert [t["role"] for t in turns] == ["user", "assistant", "user", "assistant"]
    assert [t["seq_no"] for t in turns] == [1, 2, 3, 4]
    assert turns[0]["content"] in turns[1]["content"]
    assert turns[2]["content"] in turns[3]["content"]


def test_02_two_processes_same_idempotency_key_single_model_and_tool_execution(isolated_3c21_db):
    repo = _make_repo(isolated_3c21_db)
    tenant_id = _uid("tenant-mp-idem")
    agent_id = _uid("agent-mp-idem")
    session_id = _uid("sess-mp-idem")
    _setup_agent(repo, tenant_id=tenant_id, agent_id=agent_id, enabled_tools=["lookup_order"], mcp_servers=["srv-mp"])
    repo.reserve_agent_session(session_id=session_id, tenant_id=tenant_id, agent_id=agent_id, worker_id="text-control-plane")
    tok = _make_token(tenant_id)
    tc_id = _uid("tc-mp-mcp")

    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    out_q = ctx.Queue()
    model_q = ctx.Queue()
    tool_q = ctx.Queue()

    p1 = ctx.Process(
        target=_child_run_turn,
        args=(isolated_3c21_db, tenant_id, agent_id, session_id, "Check ORD-99", "mp-idem-1", tok, "mcp_idem", barrier, out_q, model_q, tool_q, tc_id),
    )
    p2 = ctx.Process(
        target=_child_run_turn,
        args=(isolated_3c21_db, tenant_id, agent_id, session_id, "Check ORD-99", "mp-idem-1", tok, "mcp_idem", barrier, out_q, model_q, tool_q, tc_id),
    )
    p1.start()
    p2.start()
    p1.join(timeout=20)
    p2.join(timeout=20)
    assert p1.exitcode == 0 and p2.exitcode == 0

    r1, r2 = out_q.get(timeout=5), out_q.get(timeout=5)
    assert r1["ok"] and r2["ok"]
    dedups = sorted([bool(r1["result"].get("deduplicated")), bool(r2["result"].get("deduplicated"))])
    assert dedups == [False, True]
    assert r1["result"]["reply"] == r2["result"]["reply"]

    # Exactly 1 process called OpenRouter (2 rounds: tool_calls + final) and 1 tool call executed
    m_events = []
    while not model_q.empty():
        m_events.append(model_q.get())
    assert len({e[1] for e in m_events}) == 1
    assert len(m_events) == 2

    t_events = []
    while not tool_q.empty():
        t_events.append(tool_q.get())
    assert len(t_events) == 1


def test_03_two_processes_same_idempotency_key_approval_pending_reconstruction(isolated_3c21_db):
    repo = _make_repo(isolated_3c21_db)
    tenant_id = _uid("tenant-mp-app")
    agent_id = _uid("agent-mp-app")
    session_id = _uid("sess-mp-app")
    _setup_agent(
        repo,
        tenant_id=tenant_id,
        agent_id=agent_id,
        n8n_workflows=["refund_customer"],
        n8n_webhook_url="https://n8n.example.com/webhook/agent",
        n8n_workflow_policies={"refund_customer": {"enabled": True, "risk_level": "destructive_financial", "requires_human_approval": True}},
    )
    repo.reserve_agent_session(session_id=session_id, tenant_id=tenant_id, agent_id=agent_id, worker_id="text-control-plane")
    tok = _make_token(tenant_id)
    tc_id = _uid("tc-mp-app")

    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    out_q = ctx.Queue()
    model_q = ctx.Queue()
    tool_q = ctx.Queue()

    p1 = ctx.Process(
        target=_child_run_turn,
        args=(isolated_3c21_db, tenant_id, agent_id, session_id, "Refund $250", "mp-app-1", tok, "n8n_approval", barrier, out_q, model_q, tool_q, tc_id),
    )
    p2 = ctx.Process(
        target=_child_run_turn,
        args=(isolated_3c21_db, tenant_id, agent_id, session_id, "Refund $250", "mp-app-1", tok, "n8n_approval", barrier, out_q, model_q, tool_q, tc_id),
    )
    p1.start()
    p2.start()
    p1.join(timeout=20)
    p2.join(timeout=20)
    assert p1.exitcode == 0 and p2.exitcode == 0

    r1, r2 = out_q.get(timeout=5), out_q.get(timeout=5)
    assert r1["result"]["status"] == "WAITING_HUMAN_APPROVAL"
    assert r2["result"]["status"] == "WAITING_HUMAN_APPROVAL"
    assert r1["result"]["pending_approvals"][0]["tool_execution_id"] == tc_id
    assert r2["result"]["pending_approvals"][0]["tool_execution_id"] == tc_id
    assert sorted([bool(r1["result"].get("deduplicated")), bool(r2["result"].get("deduplicated"))]) == [False, True]
    m_events = []
    while not model_q.empty():
        m_events.append(model_q.get())
    assert len(m_events) == 1
    assert tool_q.empty()  # n8n never dispatched without approval


def test_04_failed_turn_never_fabricates_assistant_reply_and_retries_cleanly(isolated_3c21_db):
    repo = _make_repo(isolated_3c21_db)
    tenant_id = _uid("tenant-mp-fail")
    agent_id = _uid("agent-mp-fail")
    session_id = _uid("sess-mp-fail")
    _setup_agent(repo, tenant_id=tenant_id, agent_id=agent_id)
    repo.reserve_agent_session(session_id=session_id, tenant_id=tenant_id, agent_id=agent_id, worker_id="text-control-plane")
    tok = _make_token(tenant_id)

    ctx = multiprocessing.get_context("spawn")
    out_q = ctx.Queue()
    model_q = ctx.Queue()
    tool_q = ctx.Queue()

    p1 = ctx.Process(
        target=_child_run_turn,
        args=(isolated_3c21_db, tenant_id, agent_id, session_id, "Will fail", "mp-fail-1", tok, "fail_503", None, out_q, model_q, tool_q),
    )
    p1.start()
    p1.join(timeout=20)
    assert p1.exitcode == 0
    r1 = out_q.get(timeout=5)
    assert not r1["ok"] and r1["status_code"] == 502

    # No fabricated assistant turn and zero usage rows
    hist_mid = repo.get_voice_session_history(tenant_id=tenant_id, session_id=session_id)
    assert [t["role"] for t in hist_mid["turns"]] == ["user"]
    assert len(repo.query_tenant_usage(tenant_id)) == 0

    # Process 2 retries same idempotency_key cleanly without duplicating user turn
    p2 = ctx.Process(
        target=_child_run_turn,
        args=(isolated_3c21_db, tenant_id, agent_id, session_id, "Will fail", "mp-fail-1", tok, "ok", None, out_q, model_q, tool_q),
    )
    p2.start()
    p2.join(timeout=20)
    assert p2.exitcode == 0
    r2 = out_q.get(timeout=5)
    assert r2["ok"] and r2["result"]["status"] == "COMPLETED"

    hist_end = repo.get_voice_session_history(tenant_id=tenant_id, session_id=session_id)
    assert [t["role"] for t in hist_end["turns"]] == ["user", "assistant"]
    assert len(repo.query_tenant_usage(tenant_id)) == 1
