"""
Stage 3D.17: Text-Agent Runtime Reliability and Recovery Tests (Offline).

Runs against isolated PostgreSQL `nexus_step2e_test` (never touches `nexus_telephony`).
Covers:
1. Interrupted text turn replay after UNKNOWN tool turn (no LLM/tool re-dispatch).
2. Interrupted text turn replay after PENDING_APPROVAL tool turn (no duplicate approval).
3. Stale-worker fencing after ownership transfer & concurrent recovery deduplication.
4. Advisory-lock release after connection loss.
5. Tenant isolation during recovery.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List

import psycopg
import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
VOICE_AGENT_DIR = ROOT_DIR / "poc" / "voice-agent"
if str(VOICE_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(VOICE_AGENT_DIR))

from src.core.auth import InMemoryJTIRevocationStore, PrincipalAuthenticator
from src.core.model_adapters import OpenRouterAdapter
from src.core.model_manager import (
    ChatRequest,
    ChatResponse,
    ExecutionMode,
    ModelManager,
    ProviderType,
    TokenUsage,
)
from src.core.model_persistence import PostgresModelRepository, SessionOwnershipError
from src.core.pricing_catalogue import PricingCatalogue
from src.core.schema_migrations import apply_schema_migrations
from src.core.text_agent import execute_text_agent_turn

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"

SIGNING_KEY = "stage3d17-test-signing-key-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d17_db():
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


def _build_repo_and_mm(db_urls: Dict[str, str], mock_transport=None):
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


@pytest.mark.asyncio
async def test_interrupted_turn_replay_preserves_unknown_and_pending_without_redispatch(isolated_3d17_db) -> None:
    llm_calls = 0

    async def fail_if_called_transport(adapter, request: ChatRequest, model_meta, credential: str) -> ChatResponse:
        nonlocal llm_calls
        llm_calls += 1
        return ChatResponse(
            model_id=request.model_id or "openai/gpt-4o-mini",
            provider=ProviderType.OPENROUTER,
            content="should not run",
            usage=TokenUsage(prompt_tokens=5, completion_tokens=5, total_tokens=10),
            cost_usd=0.0001,
        )

    repo, mm = _build_repo_and_mm(isolated_3d17_db, mock_transport=fail_if_called_transport)
    tenant = _uid("t-3d17-replay")
    agent_id = _uid("ag-3d17-replay")
    repo.store_tenant_credential(tenant, "openrouter", "sk-or-test-123456")
    repo.create_agent(
        tenant,
        {
            "agent_id": agent_id,
            "name": "Recovery Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Helpful.",
            "enabled": True,
        },
        actor_id="admin",
    )

    # 1. Interrupted after UNKNOWN tool turn, before assistant turn
    sid_u = _uid("sess-u")
    repo.reserve_agent_session(
        session_id=sid_u,
        tenant_id=tenant,
        agent_id=agent_id,
        worker_id="text-control-plane",
        require_active_agent=True,
    )
    repo.append_voice_turn(
        tenant_id=tenant,
        agent_id=agent_id,
        session_id=sid_u,
        idempotency_key="k-unk:user",
        role="user",
        content="transfer funds",
    )
    repo.append_voice_turn(
        tenant_id=tenant,
        agent_id=agent_id,
        session_id=sid_u,
        idempotency_key="k-unk:tool:0:tc-1",
        role="tool",
        content="tool:wire_transfer",
        tool_execution_id="tc-1",
        tool_result={"tool_call_id": "tc-1", "status": "UNKNOWN", "reconciliation_required": True},
    )

    res_u = await execute_text_agent_turn(
        tenant_id=tenant,
        session_id=sid_u,
        user_message="transfer funds",
        actor_id="user-1",
        raw_token=None,
        model_repo=repo,
        model_manager=mm,
        idempotency_key="k-unk",
        strict_mode=True,
    )
    assert res_u["deduplicated"] is True
    assert res_u["status"] == "UNKNOWN_RECONCILIATION_REQUIRED"
    assert llm_calls == 0

    # 2. Interrupted after PENDING_APPROVAL tool turn, before assistant turn
    sid_p = _uid("sess-p")
    repo.reserve_agent_session(
        session_id=sid_p,
        tenant_id=tenant,
        agent_id=agent_id,
        worker_id="text-control-plane",
        require_active_agent=True,
    )
    repo.append_voice_turn(
        tenant_id=tenant,
        agent_id=agent_id,
        session_id=sid_p,
        idempotency_key="k-pend:user",
        role="user",
        content="update ticket",
    )
    repo.append_voice_turn(
        tenant_id=tenant,
        agent_id=agent_id,
        session_id=sid_p,
        idempotency_key="k-pend:tool:0:tc-2",
        role="tool",
        content="tool:update_ticket",
        tool_execution_id="tc-2",
        tool_result={"tool_call_id": "tc-2", "status": "PENDING_APPROVAL"},
    )

    res_p = await execute_text_agent_turn(
        tenant_id=tenant,
        session_id=sid_p,
        user_message="update ticket",
        actor_id="user-1",
        raw_token=None,
        model_repo=repo,
        model_manager=mm,
        idempotency_key="k-pend",
        strict_mode=True,
    )
    assert res_p["deduplicated"] is True
    assert res_p["status"] == "WAITING_HUMAN_APPROVAL"
    assert llm_calls == 0


def test_stale_worker_fencing_concurrent_recovery_and_tenant_isolation(isolated_3d17_db) -> None:
    repo, _ = _build_repo_and_mm(isolated_3d17_db)
    tenant_a = _uid("t-3d17-a")
    tenant_b = _uid("t-3d17-b")
    ag_a = _uid("ag-a")
    ag_b = _uid("ag-b")
    repo.create_agent(
        tenant_a,
        {"agent_id": ag_a, "name": "A", "model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "system_prompt": "A", "enabled": True},
        actor_id="admin",
    )
    repo.create_agent(
        tenant_b,
        {"agent_id": ag_b, "name": "B", "model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "system_prompt": "B", "enabled": True},
        actor_id="admin",
    )

    # 1. Worker fencing: worker-1 -> expired -> reconciled -> worker-1 fenced on old generation
    wk1 = _uid("wk-1")
    repo.register_worker(
        worker_id=wk1,
        tenant_id=tenant_a,
        runtime_instance_id="inst-3d17",
        capabilities=["text"],
        max_capacity=5,
        heartbeat_ttl_sec=60.0,
    )
    sid = _uid("sess-fence")
    own1 = repo.reserve_agent_session(
        session_id=sid,
        tenant_id=tenant_a,
        agent_id=ag_a,
        worker_id=wk1,
        lease_ttl_sec=60.0,
        require_active_agent=True,
    )
    gen1 = int(own1["fencing_generation"])

    with repo.tenant_context(tenant_a) as cur:
        cur.execute(
            "UPDATE runtime_workers SET lease_expires_at = %s WHERE worker_id = %s;",
            (time.time() - 30.0, wk1),
        )

    rec_res = repo.reconcile_stale_workers_and_sessions(tenant_id=tenant_a, worker_grace_sec=0.0)
    assert sid in rec_res["reconciled_sessions"]

    with pytest.raises(SessionOwnershipError):
        repo.renew_agent_session_lease(
            session_id=sid,
            tenant_id=tenant_a,
            agent_id=ag_a,
            worker_id=wk1,
            expected_generation=gen1,
        )
    with pytest.raises(SessionOwnershipError):
        repo.activate_agent_session(
            session_id=sid,
            tenant_id=tenant_a,
            agent_id=ag_a,
            worker_id=wk1,
            expected_generation=gen1,
        )

    # 2. Concurrent stale execution recovery + tenant isolation
    ex_a = _uid("exec-a")
    ex_b = _uid("exec-b")
    repo.register_tool_execution(
        tenant_id=tenant_a,
        tool_execution_id=ex_a,
        tool_name="t_a",
        arguments={"x": 1},
        requires_human_approval=False,
    )
    repo.start_tool_execution_fenced(tenant_a, ex_a)
    repo.register_tool_execution(
        tenant_id=tenant_b,
        tool_execution_id=ex_b,
        tool_name="t_b",
        arguments={"x": 2},
        requires_human_approval=False,
    )
    repo.start_tool_execution_fenced(tenant_b, ex_b)

    # Age heartbeats in DB
    with psycopg.connect(isolated_3d17_db["maint_url"], autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE model_tool_executions SET heartbeat_at = %s WHERE tool_execution_id IN (%s, %s);",
                (time.time() - 300.0, ex_a, ex_b),
            )

    # Tenant-scoped recovery for tenant_a must NOT touch tenant_b
    barrier = threading.Barrier(2)
    results: List[List[Dict[str, Any]]] = []
    lock = threading.Lock()

    def run_recover():
        r_local, _ = _build_repo_and_mm(isolated_3d17_db)
        barrier.wait(timeout=5.0)
        rec = r_local.recover_stale_executions(stale_timeout_sec=60.0, tenant_id=tenant_a)
        with lock:
            results.append(rec)

    t1 = threading.Thread(target=run_recover)
    t2 = threading.Thread(target=run_recover)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    total_recovered = sum(len(r) for r in results)
    assert total_recovered == 1
    assert repo.get_tool_execution_record(tenant_a, ex_a)["status"] == "UNKNOWN"
    assert repo.get_tool_execution_record(tenant_b, ex_b)["status"] == "EXECUTING"


def test_advisory_lock_released_on_connection_loss(isolated_3d17_db) -> None:
    repo1, _ = _build_repo_and_mm(isolated_3d17_db)
    repo2, _ = _build_repo_and_mm(isolated_3d17_db)
    tenant = _uid("t-3d17-lock")
    sid = _uid("sess-lock")

    conn1 = repo1.acquire_session_turn_lock(tenant_id=tenant, session_id=sid)
    assert conn1 is not None
    # Simulate abrupt process/connection loss without calling release_session_turn_lock
    conn1.close()

    # Second worker must be able to acquire the session lock immediately
    conn2 = repo2.acquire_session_turn_lock(tenant_id=tenant, session_id=sid)
    assert conn2 is not None
    repo2.release_session_turn_lock(conn2, tenant_id=tenant, session_id=sid)
