"""
Stage 3D.19: Text-Agent Recovery Consistency and Operational Observability Tests (Offline).

Runs against isolated PostgreSQL `nexus_step2e_test` (never touches `nexus_telephony`).
Covers all 12 required deterministic multi-tool, multiprocess, ordering, isolation,
and low-cardinality observability scenarios.
"""

from __future__ import annotations

import asyncio
import logging
import multiprocessing
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List

import jwt
import psycopg
import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
VOICE_AGENT_DIR = ROOT_DIR / "poc" / "voice-agent"
if str(VOICE_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(VOICE_AGENT_DIR))

from src.core.auth import DEFAULT_AUDIENCE, DEFAULT_ISSUER, InMemoryJTIRevocationStore, PrincipalAuthenticator
from src.core.model_adapters import OpenRouterAdapter
from src.core.model_manager import (
    ChatRequest,
    ChatResponse,
    ExecutionMode,
    ModelManager,
    ProviderType,
    TokenUsage,
    ToolCall,
)
from src.core.model_persistence import PostgresModelRepository
from src.core.observability import GLOBAL_METRICS
from src.core.pricing_catalogue import PricingCatalogue
from src.core.schema_migrations import apply_schema_migrations
from src.core.text_agent import TextAgentError, execute_text_agent_turn
from src.tools.mcp_bridge import MCPToolBridge, TenantScopedMCPRegistry

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"

SIGNING_KEY = "stage3d19-test-signing-key-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d19_db():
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


def _make_token(tenant_id: str, principal_id: str, permissions: List[str]) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": principal_id,
            "tenant_id": tenant_id,
            "permissions": permissions,
            "iat": now,
            "exp": now + 600,
            "jti": uuid.uuid4().hex,
            "iss": DEFAULT_ISSUER,
            "aud": DEFAULT_AUDIENCE,
        },
        SIGNING_KEY,
        algorithm="HS256",
    )


def _build_runtime(db_urls: Dict[str, str], mock_transport=None):
    auth = PrincipalAuthenticator(
        signing_key=SIGNING_KEY,
        revocation_store=InMemoryJTIRevocationStore(),
    )
    repo = PostgresModelRepository(
        pg_uri=db_urls["app_url"],
        maintenance_pg_uri=db_urls["maint_url"],
        master_kek=MASTER_KEK_STR.encode("utf-8"),
        authenticator=auth,
        use_pool=False,
    )
    mm = ModelManager(
        persistence=repo,
        pricing_catalogue=PricingCatalogue(),
        execution_mode=ExecutionMode.LIVE_ONLY,
        require_persistence=True,
        allow_direct_provider_fallback=False,
        register_default_openrouter=False,
    )
    adapter = OpenRouterAdapter()
    adapter.mock_network_transport = mock_transport
    mm.register_adapter(ProviderType.OPENROUTER, adapter)
    return repo, mm


def _setup_agent_and_session(repo: PostgresModelRepository, tenant: str, tools: List[str]):
    ag_id = _uid("ag-3d19")
    sid = _uid("sess-3d19")
    repo.store_tenant_credential(tenant, "openrouter", "sk-or-secret-3d19-key")
    repo.create_agent(
        tenant,
        {
            "agent_id": ag_id,
            "name": "Stage 3D.19 Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Helpful.",
            "enabled": True,
            "voice_config": {"enabled_tools": tools},
        },
        actor_id="admin",
    )
    repo.reserve_agent_session(
        session_id=sid,
        tenant_id=tenant,
        agent_id=ag_id,
        worker_id="text-control-plane",
        require_active_agent=True,
    )
    return ag_id, sid


@pytest.mark.asyncio
async def test_multi_tool_recovery_ordering_and_unknown_preservation(isolated_3d19_db) -> None:
    seen_tool_msgs: List[List[Dict[str, Any]]] = []

    async def transport(adapter, request: ChatRequest, model_meta, credential: str) -> ChatResponse:
        tool_msgs = [m for m in request.messages if m.get("role") == "tool"]
        seen_tool_msgs.append(tool_msgs)
        return ChatResponse(
            model_id=request.model_id or "openai/gpt-4o-mini",
            provider=ProviderType.OPENROUTER,
            content="combined multi-tool reply",
            usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            cost_usd=0.0001,
        )

    repo, mm = _build_runtime(isolated_3d19_db, mock_transport=transport)
    tenant = _uid("t-3d19-mt")
    ag_id, sid = _setup_agent_and_session(repo, tenant, ["tool_1", "tool_2"])

    # Case 1: Multi-tool turn where tc1 committed + persisted tool turn, tc2 committed in DB (before tool-turn persistence)
    repo.append_voice_turn(
        tenant_id=tenant, agent_id=ag_id, session_id=sid,
        idempotency_key="mt-1:user", role="user", content="run two tools",
    )
    tc1 = _uid("tc-mt-1")
    tc2 = _uid("tc-mt-2")
    repo.register_tool_execution(
        tenant_id=tenant, tool_execution_id=tc1, tool_name="tool_1", arguments={"step": 1},
        requires_human_approval=False, session_id=sid, agent_id=ag_id,
    )
    n1 = repo.start_tool_execution_fenced(tenant, tc1)
    repo.commit_tool_execution(tenant, tc1, {"val": "one"}, expected_nonce=n1)
    repo.append_voice_turn(
        tenant_id=tenant, agent_id=ag_id, session_id=sid,
        idempotency_key=f"mt-1:tool:0:{tc1}", role="tool", content="tool:tool_1",
        tool_execution_id=tc1, tool_result={"tool_execution_id": tc1, "tool_name": "tool_1", "status": "COMMITTED", "result": {"val": "one"}},
    )
    repo.register_tool_execution(
        tenant_id=tenant, tool_execution_id=tc2, tool_name="tool_2", arguments={"step": 2},
        requires_human_approval=False, session_id=sid, agent_id=ag_id,
    )
    n2 = repo.start_tool_execution_fenced(tenant, tc2)
    repo.commit_tool_execution(tenant, tc2, {"val": "two"}, expected_nonce=n2)

    res = await execute_text_agent_turn(
        tenant_id=tenant, session_id=sid, user_message="run two tools", actor_id="user-1",
        raw_token=None, model_repo=repo, model_manager=mm, idempotency_key="mt-1", strict_mode=True,
    )
    assert res["status"] == "COMPLETED"
    assert res["reply"] == "combined multi-tool reply"
    # Tool results preserve [tc1, tc2] ordering
    assert [r["tool_execution_id"] for r in res["tool_results"]] == [tc1, tc2]
    assert [m["tool_call_id"] for m in seen_tool_msgs[-1]] == [tc1, tc2]

    # Case 2: Multi-tool turn where tc3 committed and tc4 became UNKNOWN -> halts as UNKNOWN_RECONCILIATION_REQUIRED
    sid2 = _uid("sess-3d19-mt2")
    repo.reserve_agent_session(
        session_id=sid2, tenant_id=tenant, agent_id=ag_id,
        worker_id="text-control-plane", require_active_agent=True,
    )
    repo.append_voice_turn(
        tenant_id=tenant, agent_id=ag_id, session_id=sid2,
        idempotency_key="mt-2:user", role="user", content="run two tools 2",
    )
    tc3 = _uid("tc-mt-3")
    tc4 = _uid("tc-mt-4")
    repo.register_tool_execution(
        tenant_id=tenant, tool_execution_id=tc3, tool_name="tool_1", arguments={"step": 1},
        requires_human_approval=False, session_id=sid2, agent_id=ag_id,
    )
    n3 = repo.start_tool_execution_fenced(tenant, tc3)
    repo.commit_tool_execution(tenant, tc3, {"val": "three"}, expected_nonce=n3)
    repo.register_tool_execution(
        tenant_id=tenant, tool_execution_id=tc4, tool_name="tool_2", arguments={"step": 2},
        requires_human_approval=False, session_id=sid2, agent_id=ag_id,
    )
    n4 = repo.start_tool_execution_fenced(tenant, tc4)
    repo.fail_tool_execution(tenant, tc4, "ambiguous timeout", is_ambiguous=True, expected_nonce=n4)

    calls_before = len(seen_tool_msgs)
    res2 = await execute_text_agent_turn(
        tenant_id=tenant, session_id=sid2, user_message="run two tools 2", actor_id="user-1",
        raw_token=None, model_repo=repo, model_manager=mm, idempotency_key="mt-2", strict_mode=True,
    )
    assert res2["status"] == "UNKNOWN_RECONCILIATION_REQUIRED"
    assert res2["deduplicated"] is True
    assert [r["tool_execution_id"] for r in res2["tool_results"]] == [tc3, tc4]
    assert len(seen_tool_msgs) == calls_before


@pytest.mark.asyncio
async def test_turn_isolation_corrupt_payload_and_observability(isolated_3d19_db, caplog: pytest.LogCaptureFixture) -> None:
    async def transport(adapter, request: ChatRequest, model_meta, credential: str) -> ChatResponse:
        return ChatResponse(
            model_id=request.model_id or "openai/gpt-4o-mini",
            provider=ProviderType.OPENROUTER,
            content="ok",
            usage=TokenUsage(prompt_tokens=5, completion_tokens=5, total_tokens=10),
            cost_usd=0.0001,
        )

    repo, mm = _build_runtime(isolated_3d19_db, mock_transport=transport)
    tenant = _uid("t-3d19-iso")
    ag_id, sid = _setup_agent_and_session(repo, tenant, ["tool_1"])

    # Turn 1 interrupted with unrecorded UNKNOWN execution tc_old
    repo.append_voice_turn(
        tenant_id=tenant, agent_id=ag_id, session_id=sid,
        idempotency_key="t1:user", role="user", content="turn 1",
    )
    tc_old = _uid("tc-old")
    repo.register_tool_execution(
        tenant_id=tenant, tool_execution_id=tc_old, tool_name="tool_1", arguments={"x": 1},
        requires_human_approval=False, session_id=sid, agent_id=ag_id,
    )
    n_old = repo.start_tool_execution_fenced(tenant, tc_old)
    repo.fail_tool_execution(tenant, tc_old, "old unknown", is_ambiguous=True, expected_nonce=n_old)

    await asyncio.sleep(0.02)

    # Turn 2 starts later on same session with its own COMMITTED execution tc_new
    repo.append_voice_turn(
        tenant_id=tenant, agent_id=ag_id, session_id=sid,
        idempotency_key="t2:user", role="user", content="turn 2",
    )
    tc_new = _uid("tc-new")
    repo.register_tool_execution(
        tenant_id=tenant, tool_execution_id=tc_new, tool_name="tool_1", arguments={"x": 2},
        requires_human_approval=False, session_id=sid, agent_id=ag_id,
    )
    n_new = repo.start_tool_execution_fenced(tenant, tc_new)
    repo.commit_tool_execution(tenant, tc_new, {"ok": 2}, expected_nonce=n_new)

    # Replaying Turn 2 must NOT consume Turn 1's older tc_old
    res_t2 = await execute_text_agent_turn(
        tenant_id=tenant, session_id=sid, user_message="turn 2", actor_id="user-1",
        raw_token=None, model_repo=repo, model_manager=mm, idempotency_key="t2", strict_mode=True,
    )
    assert res_t2["status"] == "COMPLETED"
    assert [r["tool_execution_id"] for r in res_t2["tool_results"]] == [tc_new]

    # Missing/corrupt committed result_payload must fail closed & increment failure metric
    sid_bad = _uid("sess-bad-payload")
    repo.reserve_agent_session(
        session_id=sid_bad, tenant_id=tenant, agent_id=ag_id,
        worker_id="text-control-plane", require_active_agent=True,
    )
    repo.append_voice_turn(
        tenant_id=tenant, agent_id=ag_id, session_id=sid_bad,
        idempotency_key="bad:user", role="user", content="bad",
    )
    tc_bad = _uid("tc-bad")
    repo.register_tool_execution(
        tenant_id=tenant, tool_execution_id=tc_bad, tool_name="tool_1", arguments={"x": 9},
        requires_human_approval=False, session_id=sid_bad, agent_id=ag_id,
    )
    n_bad = repo.start_tool_execution_fenced(tenant, tc_bad)
    repo.commit_tool_execution(tenant, tc_bad, {"ok": True}, expected_nonce=n_bad)
    with psycopg.connect(isolated_3d19_db["maint_url"], autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE model_tool_executions SET result_payload = NULL WHERE tool_execution_id = %s;", (tc_bad,))

    with caplog.at_level(logging.WARNING):
        with pytest.raises(TextAgentError) as exc_bad:
            await execute_text_agent_turn(
                tenant_id=tenant, session_id=sid_bad, user_message="bad", actor_id="user-1",
                raw_token=None, model_repo=repo, model_manager=mm, idempotency_key="bad", strict_mode=True,
            )
    assert exc_bad.value.error_code == "ERR_TOOL_RESULT_UNAVAILABLE"

    # Verify low-cardinality Prometheus metric exported without tenant/session/execution IDs or secrets
    prom = GLOBAL_METRICS.export_prometheus_text()
    assert "nexus_text_recovery_outcomes_total" in prom
    assert tenant not in prom
    assert sid_bad not in prom
    assert tc_bad not in prom
    assert "sk-or-secret" not in prom
    for rec in caplog.records:
        msg = rec.getMessage()
        assert tenant not in msg
        assert tc_bad not in msg
        assert "sk-or-secret" not in msg

    # Tenant isolation check
    assert repo.find_session_tool_executions(_uid("t-other"), sid) == []


def _mp_advisory_worker(db_urls: Dict[str, str], tenant: str, sid: str, barrier, out_q) -> None:
    repo, _ = _build_runtime(db_urls)
    barrier.wait(timeout=10.0)
    conn = repo.acquire_session_turn_lock(tenant_id=tenant, session_id=sid)
    t_acq = time.monotonic()
    time.sleep(0.05)
    t_rel = time.monotonic()
    repo.release_session_turn_lock(conn, tenant_id=tenant, session_id=sid)
    out_q.put((t_acq, t_rel))


def test_advisory_lock_serializes_across_independent_processes(isolated_3d19_db) -> None:
    tenant = _uid("t-3d19-mp-lock")
    sid = _uid("sess-mp-lock")
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    q = ctx.Queue()
    p1 = ctx.Process(target=_mp_advisory_worker, args=(isolated_3d19_db, tenant, sid, barrier, q))
    p2 = ctx.Process(target=_mp_advisory_worker, args=(isolated_3d19_db, tenant, sid, barrier, q))
    p1.start()
    p2.start()
    p1.join(timeout=15.0)
    p2.join(timeout=15.0)
    assert p1.exitcode == 0 and p2.exitcode == 0

    w1 = q.get(timeout=2.0)
    w2 = q.get(timeout=2.0)
    first, second = (w1, w2) if w1[0] <= w2[0] else (w2, w1)
    assert second[0] >= first[1] - 0.005  # strictly non-overlapping critical sections
