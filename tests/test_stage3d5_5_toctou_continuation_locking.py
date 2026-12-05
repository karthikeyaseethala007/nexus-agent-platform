"""
Stage 3D.5.5: Durable Approval Authorization TOCTOU & Locking Concurrency Tests (Offline)
Runs against isolated PostgreSQL `nexus_step2e_test` (never touches `nexus_telephony`).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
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
from src.core.agent_config import AgentConfigurationError
from src.core.model_adapters import OpenRouterAdapter
from src.core.model_manager import ExecutionMode, ModelManager, ModelManagerError, ProviderType
from src.core.model_persistence import ApprovalReplayError, ConcurrentToolExecutionError, PostgresModelRepository
from src.core.pricing_catalogue import PricingCatalogue
from src.core.schema_migrations import apply_schema_migrations
from src.tools.n8n_bridge import N8NWorkflowBridge

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"

SIGNING_KEY = "stage3d55-test-signing-key-at-least-32-bytes!"
N8N_SECRET = "stage3d55-n8n-webhook-secret-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d55_db():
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


def _make_token(tenant_id: str, *, principal_id: str = "user-3d55") -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": principal_id,
            "tenant_id": tenant_id,
            "permissions": ["agent:read", "agent:write", "model:read", "tool:read", "tool:execute", "tool:approve"],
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


def _setup_tenant_agent_session(
    db_urls: Dict[str, str],
    *,
    n8n_handler: Any,
):
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    repo = _make_repo(db_urls, auth=auth)
    tenant_id = _uid("tenant-3d55")
    agent_id = _uid("ag-3d55")
    session_id = _uid("sess-3d55")

    repo.store_tenant_credential(tenant_id=tenant_id, provider="openrouter", raw_api_key="sk-or-v1-3d55-secret")
    repo.upsert_model_config(tenant_id, {"model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True})
    repo.upsert_agent(
        tenant_id,
        {
            "agent_id": agent_id,
            "name": "TOCTOU Test Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "system_prompt": "Helpful agent.",
            "enabled": True,
            "voice_config": {
                "n8n_workflows": ["refund_customer"],
                "n8n_webhook_url": "https://n8n.example.com/webhook/agent",
                "n8n_workflow_policies": {
                    "refund_customer": {"enabled": True, "risk_level": "destructive_financial", "requires_human_approval": True}
                },
            },
        },
    )
    repo.reserve_agent_session(
        session_id=session_id,
        tenant_id=tenant_id,
        agent_id=agent_id,
        worker_id="text-api",
        lease_ttl_sec=600.0,
    )

    mm = ModelManager(
        persistence=repo,
        pricing_catalogue=PricingCatalogue(),
        execution_mode=ExecutionMode.LIVE_ONLY,
        require_persistence=True,
        allow_direct_provider_fallback=False,
        register_default_openrouter=True,
    )
    mm.register_adapter(
        ProviderType.OPENROUTER,
        OpenRouterAdapter(http_transport=httpx.MockTransport(lambda req: httpx.Response(200, json={}))),
    )
    bridge = N8NWorkflowBridge(
        webhook_url="https://n8n.example.com/webhook/agent",
        mock_mode=False,
        strict_mode=True,
        max_retries=0,
        signing_secret=N8N_SECRET,
        dns_resolver=lambda host: ["93.184.216.34"],
        http_transport=n8n_handler,
    )
    return repo, mm, bridge, tenant_id, agent_id, session_id


def _create_approved_tool(
    repo: PostgresModelRepository,
    *,
    tenant_id: str,
    agent_id: str,
    session_id: str,
    tool_name: str = "refund_customer",
) -> str:
    tc_id = _uid("tc-3d55")
    repo.register_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=tc_id,
        tool_name=tool_name,
        arguments={"amount": 100, "currency": "USD"},
        requires_human_approval=True,
        request_token=_make_token(tenant_id, principal_id="req-3d55"),
        session_id=session_id,
        agent_id=agent_id,
    )
    repo.approve_tool_execution(
        tenant_id=tenant_id,
        tool_execution_id=tc_id,
        approval_token=_make_token(tenant_id, principal_id="app-3d55"),
    )
    return tc_id


def test_01_02_03_04_racing_revocation_disablement_termination_and_policy_change(isolated_3d55_db):
    n8n_calls: List[str] = []

    def n8n_handler(req: Any, t: float) -> bytes:
        n8n_calls.append("dispatched")
        return b'{"ok": true}'

    # 1. Agent revocation racing with continuation (serialized by control_agents FOR UPDATE)
    repo, mm, bridge, tenant_id, agent_id, session_id = _setup_tenant_agent_session(
        isolated_3d55_db, n8n_handler=n8n_handler
    )
    tc_rev = _create_approved_tool(repo, tenant_id=tenant_id, agent_id=agent_id, session_id=session_id)
    repo_mut = _make_repo(isolated_3d55_db)

    # Hold control_agents FOR UPDATE briefly while continuation waits, then revoke & commit
    lock_acquired = threading.Event()
    proceed_revoke = threading.Event()

    def _revoke_under_lock():
        with repo_mut.tenant_context(tenant_id) as cur:
            cur.execute("SELECT version FROM control_agents WHERE agent_id = %s FOR UPDATE;", (agent_id,))
            lock_acquired.set()
            proceed_revoke.wait(timeout=5.0)
            cur.execute(
                "UPDATE control_agents SET enabled = FALSE, revoked = TRUE, version = version + 1 WHERE agent_id = %s;",
                (agent_id,),
            )

    t_rev = threading.Thread(target=_revoke_under_lock, daemon=True)
    t_rev.start()
    assert lock_acquired.wait(timeout=5.0)

    def _run_cont(tc: str):
        return asyncio.run(
            mm.execute_approved_tool_execution(
                tenant_id=tenant_id,
                tool_execution_id=tc,
                continuation_requested_by="exec-3d55",
                n8n_bridge=bridge,
            )
        )

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(_run_cont, tc_rev)
        time.sleep(0.05)  # allow continuation thread to block on control_agents FOR UPDATE
        proceed_revoke.set()
        t_rev.join(timeout=5.0)
        with pytest.raises(AgentConfigurationError):
            fut.result(timeout=5.0)
    assert n8n_calls == []
    assert repo.get_tool_execution_record(tenant_id, tc_rev)["status"] == "PENDING"

    # 2. Agent disablement racing with continuation
    repo2, mm2, bridge2, t2, a2, s2 = _setup_tenant_agent_session(isolated_3d55_db, n8n_handler=n8n_handler)
    tc_dis = _create_approved_tool(repo2, tenant_id=t2, agent_id=a2, session_id=s2)
    repo2_mut = _make_repo(isolated_3d55_db)
    lock_dis = threading.Event()
    go_dis = threading.Event()

    def _disable_under_lock():
        with repo2_mut.tenant_context(t2) as cur:
            cur.execute("SELECT version FROM control_agents WHERE agent_id = %s FOR UPDATE;", (a2,))
            lock_dis.set()
            go_dis.wait(timeout=5.0)
            cur.execute("UPDATE control_agents SET enabled = FALSE, version = version + 1 WHERE agent_id = %s;", (a2,))

    t_dis = threading.Thread(target=_disable_under_lock, daemon=True)
    t_dis.start()
    assert lock_dis.wait(timeout=5.0)
    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(
            lambda: asyncio.run(
                mm2.execute_approved_tool_execution(
                    tenant_id=t2, tool_execution_id=tc_dis, continuation_requested_by="exec-3d55", n8n_bridge=bridge2
                )
            )
        )
        time.sleep(0.05)
        go_dis.set()
        t_dis.join(timeout=5.0)
        with pytest.raises(AgentConfigurationError):
            fut.result(timeout=5.0)
    assert n8n_calls == []
    assert repo2.get_tool_execution_record(t2, tc_dis)["status"] == "PENDING"

    # 3. Session termination racing with continuation (serialized by agent_session_ownership FOR UPDATE)
    repo3, mm3, bridge3, t3, a3, s3 = _setup_tenant_agent_session(isolated_3d55_db, n8n_handler=n8n_handler)
    tc_term = _create_approved_tool(repo3, tenant_id=t3, agent_id=a3, session_id=s3)
    repo3_mut = _make_repo(isolated_3d55_db)
    lock_term = threading.Event()
    go_term = threading.Event()

    def _terminate_under_lock():
        with repo3_mut.tenant_context(t3) as cur:
            cur.execute("SELECT lifecycle_state FROM agent_session_ownership WHERE session_id = %s FOR UPDATE;", (s3,))
            lock_term.set()
            go_term.wait(timeout=5.0)
            cur.execute("UPDATE agent_session_ownership SET lifecycle_state = 'TERMINATED' WHERE session_id = %s;", (s3,))

    t_term = threading.Thread(target=_terminate_under_lock, daemon=True)
    t_term.start()
    assert lock_term.wait(timeout=5.0)
    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(
            lambda: asyncio.run(
                mm3.execute_approved_tool_execution(
                    tenant_id=t3, tool_execution_id=tc_term, continuation_requested_by="exec-3d55", n8n_bridge=bridge3
                )
            )
        )
        time.sleep(0.05)
        go_term.set()
        t_term.join(timeout=5.0)
        with pytest.raises(ModelManagerError):
            fut.result(timeout=5.0)
    assert n8n_calls == []
    assert repo3.get_tool_execution_record(t3, tc_term)["status"] == "PENDING"

    # 4. Policy modification racing with continuation
    repo4, mm4, bridge4, t4, a4, s4 = _setup_tenant_agent_session(isolated_3d55_db, n8n_handler=n8n_handler)
    tc_pol = _create_approved_tool(repo4, tenant_id=t4, agent_id=a4, session_id=s4)
    repo4_mut = _make_repo(isolated_3d55_db)
    lock_pol = threading.Event()
    go_pol = threading.Event()

    def _disable_policy_under_lock():
        with repo4_mut.tenant_context(t4) as cur:
            cur.execute("SELECT voice_config FROM control_agents WHERE agent_id = %s FOR UPDATE;", (a4,))
            vc = dict(cur.fetchone()[0])
            lock_pol.set()
            go_pol.wait(timeout=5.0)
            vc["n8n_workflow_policies"]["refund_customer"]["enabled"] = False
            cur.execute(
                "UPDATE control_agents SET voice_config = %s, version = version + 1 WHERE agent_id = %s;",
                (json.dumps(vc), a4),
            )

    t_pol = threading.Thread(target=_disable_policy_under_lock, daemon=True)
    t_pol.start()
    assert lock_pol.wait(timeout=5.0)
    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(
            lambda: asyncio.run(
                mm4.execute_approved_tool_execution(
                    tenant_id=t4, tool_execution_id=tc_pol, continuation_requested_by="exec-3d55", n8n_bridge=bridge4
                )
            )
        )
        time.sleep(0.05)
        go_pol.set()
        t_pol.join(timeout=5.0)
        with pytest.raises(ModelManagerError):
            fut.result(timeout=5.0)
    assert n8n_calls == []
    assert repo4.get_tool_execution_record(t4, tc_pol)["status"] == "PENDING"


def test_05_06_07_concurrent_claim_deadlock_free_and_dispatch_outside_tx(isolated_3d55_db):
    observed_during_dispatch: Dict[str, Any] = {}

    def n8n_handler_inspecting_db(req: Any, t: float) -> bytes:
        # 7. Verify during external network dispatch that the DB claim transaction ALREADY committed
        # and no row lock is held on control_agents or model_tool_executions.
        tc_id = observed_during_dispatch.get("active_tc_id")
        tenant_id = observed_during_dispatch.get("tenant_id")
        agent_id = observed_during_dispatch.get("agent_id")
        if tc_id and tenant_id and agent_id:
            repo_obs = _make_repo(isolated_3d55_db)
            rec = repo_obs.get_tool_execution_record(tenant_id, tc_id)
            observed_during_dispatch["status_during_dispatch"] = rec["status"]
            # Must be able to acquire control_agents FOR UPDATE NOWAIT without blocking!
            with repo_obs.tenant_context(tenant_id) as cur:
                cur.execute("SELECT agent_id FROM control_agents WHERE agent_id = %s FOR UPDATE NOWAIT;", (agent_id,))
                observed_during_dispatch["agent_lock_free_during_dispatch"] = cur.fetchone() is not None
        return b'{"ok": true}'

    # 7. Verify network dispatch occurs outside DB transaction
    repo, mm, bridge, tenant_id, agent_id, session_id = _setup_tenant_agent_session(
        isolated_3d55_db, n8n_handler=n8n_handler_inspecting_db
    )
    tc_obs = _create_approved_tool(repo, tenant_id=tenant_id, agent_id=agent_id, session_id=session_id)
    observed_during_dispatch.update({"active_tc_id": tc_obs, "tenant_id": tenant_id, "agent_id": agent_id})
    res = asyncio.run(
        mm.execute_approved_tool_execution(
            tenant_id=tenant_id,
            tool_execution_id=tc_obs,
            continuation_requested_by="exec-3d55",
            n8n_bridge=bridge,
        )
    )
    assert res["status"] == "COMMITTED"
    assert observed_during_dispatch["status_during_dispatch"] == "EXECUTING"
    assert observed_during_dispatch["agent_lock_free_during_dispatch"] is True

    # 5. Concurrent continuation on same tool_execution_id across real threads -> 1 COMMITTED, 1 rejected, 1 dispatch
    observed_during_dispatch.clear()
    dispatch_count = 0
    dispatch_lock = threading.Lock()

    def n8n_counter(req: Any, t: float) -> bytes:
        nonlocal dispatch_count
        with dispatch_lock:
            dispatch_count += 1
        time.sleep(0.05)
        return b'{"ok": true}'

    repo_c, mm_c, bridge_c, tc_t, tc_a, tc_s = _setup_tenant_agent_session(
        isolated_3d55_db, n8n_handler=n8n_counter
    )
    tc_race = _create_approved_tool(repo_c, tenant_id=tc_t, agent_id=tc_a, session_id=tc_s)
    barrier = threading.Barrier(2)

    def _race_worker(actor: str):
        local_repo = _make_repo(isolated_3d55_db)
        local_mm = ModelManager(
            persistence=local_repo,
            pricing_catalogue=PricingCatalogue(),
            execution_mode=ExecutionMode.LIVE_ONLY,
            require_persistence=True,
            allow_direct_provider_fallback=False,
            register_default_openrouter=True,
        )
        local_mm.register_adapter(
            ProviderType.OPENROUTER,
            OpenRouterAdapter(http_transport=httpx.MockTransport(lambda req: httpx.Response(200, json={}))),
        )
        barrier.wait(timeout=5.0)
        return asyncio.run(
            local_mm.execute_approved_tool_execution(
                tenant_id=tc_t,
                tool_execution_id=tc_race,
                continuation_requested_by=actor,
                n8n_bridge=bridge_c,
            )
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_race_worker, "exec-a")
        f2 = pool.submit(_race_worker, "exec-b")
        outcomes = []
        for f in (f1, f2):
            try:
                outcomes.append(f.result(timeout=10.0))
            except Exception as exc:
                outcomes.append(exc)

    ok_res = [o for o in outcomes if isinstance(o, dict) and o.get("status") == "COMMITTED"]
    err_res = [o for o in outcomes if isinstance(o, (ConcurrentToolExecutionError, ApprovalReplayError))]
    assert len(ok_res) == 1, outcomes
    assert len(err_res) == 1, outcomes
    assert dispatch_count == 1

    # 6. Deadlock-free stress test: concurrent continuation + enable/disable + policy update + session termination
    repo_d, mm_d, bridge_d, td, ad, sd = _setup_tenant_agent_session(isolated_3d55_db, n8n_handler=n8n_counter)
    tc_ids = [_create_approved_tool(repo_d, tenant_id=td, agent_id=ad, session_id=sd) for _ in range(4)]
    stress_barrier = threading.Barrier(4)
    stress_errors: List[Exception] = []

    def _stress_cont(idx: int):
        r_l = _make_repo(isolated_3d55_db)
        m_l = ModelManager(
            persistence=r_l,
            pricing_catalogue=PricingCatalogue(),
            execution_mode=ExecutionMode.LIVE_ONLY,
            require_persistence=True,
            allow_direct_provider_fallback=False,
            register_default_openrouter=True,
        )
        m_l.register_adapter(
            ProviderType.OPENROUTER,
            OpenRouterAdapter(http_transport=httpx.MockTransport(lambda req: httpx.Response(200, json={}))),
        )
        stress_barrier.wait(timeout=5.0)
        for tc in tc_ids:
            try:
                asyncio.run(
                    m_l.execute_approved_tool_execution(
                        tenant_id=td,
                        tool_execution_id=tc,
                        continuation_requested_by=f"stress-{idx}",
                        n8n_bridge=bridge_d,
                    )
                )
            except (ConcurrentToolExecutionError, ApprovalReplayError, AgentConfigurationError, ModelManagerError):
                pass
            except Exception as exc:
                stress_errors.append(exc)

    def _stress_mutator():
        r_m = _make_repo(isolated_3d55_db)
        stress_barrier.wait(timeout=5.0)
        for i in range(4):
            try:
                r_m.set_agent_enabled(td, ad, enabled=(i % 2 == 0))
            except Exception as exc:
                if "deadlock" in str(exc).lower():
                    stress_errors.append(exc)
        try:
            r_m.terminate_agent_session(session_id=sd, tenant_id=td, agent_id=ad, worker_id="text-api")
        except Exception as exc:
            if "deadlock" in str(exc).lower():
                stress_errors.append(exc)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(_stress_cont, 0), pool.submit(_stress_cont, 1), pool.submit(_stress_cont, 2), pool.submit(_stress_mutator)]
        for f in futs:
            f.result(timeout=15.0)

    assert stress_errors == [], f"Unexpected concurrency/deadlock errors: {stress_errors}"
