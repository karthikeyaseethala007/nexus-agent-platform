"""
Stage 3D.26: Automated Maintenance Runner Tests (Offline).

Runs against isolated PostgreSQL `nexus_step2e_test` (never touches `nexus_telephony`).
Covers all 14 required maintenance runner, single-runner protection, fencing,
UNKNOWN-preservation, timeout/retry, graceful shutdown, metrics, and role-isolation tests.
"""

from __future__ import annotations

import asyncio
import logging
import multiprocessing
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict

import psycopg
import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
VOICE_AGENT_DIR = ROOT_DIR / "poc" / "voice-agent"
if str(VOICE_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(VOICE_AGENT_DIR))

from src.core.auth import InMemoryJTIRevocationStore, PrincipalAuthenticator
from src.core.db_config import MaintenanceAuthorizationError
from src.core.maintenance_runner import (
    MaintenanceRunner,
    MaintenanceRunnerConfig,
    MaintenanceRunnerModeError,
)
from src.core.model_persistence import PostgresModelRepository, SessionOwnershipError
from src.core.observability import GLOBAL_METRICS
from src.core.schema_migrations import apply_schema_migrations

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"

SIGNING_KEY = "stage3d26-test-signing-key-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d26_db():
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


def _make_app_repo(db_urls: Dict[str, str]) -> PostgresModelRepository:
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    return PostgresModelRepository(
        pg_uri=db_urls["app_url"],
        maintenance_pg_uri=db_urls["maint_url"],
        master_kek=MASTER_KEK_STR.encode("utf-8"),
        authenticator=auth,
        use_pool=False,
    )


def test_runner_disabled_by_default_and_rejects_non_maintenance_role(isolated_3d26_db) -> None:
    with pytest.raises(MaintenanceRunnerModeError):
        MaintenanceRunner(MaintenanceRunnerConfig())

    runner_bad = MaintenanceRunner(
        MaintenanceRunnerConfig(maintenance_mode_enabled=True, max_retries=0),
        maintenance_db_url=isolated_3d26_db["app_url"],
    )
    with pytest.raises(MaintenanceAuthorizationError):
        asyncio.run(runner_bad.run_once())
    assert runner_bad.health_snapshot()["status"] == "unhealthy"


@pytest.mark.asyncio
async def test_runner_reconciles_workers_sessions_and_stale_executions_without_kek(
    isolated_3d26_db,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    app_repo = _make_app_repo(isolated_3d26_db)
    tenant_a = _uid("t-3d26-a")
    tenant_b = _uid("t-3d26-b")
    ag_a = _uid("ag-a")
    wk_a = _uid("wk-a")
    sid_a = _uid("sess-a")
    ex_a = _uid("exec-a")

    app_repo.create_agent(
        tenant_a,
        {"agent_id": ag_a, "name": "A", "model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "system_prompt": "A", "enabled": True},
        actor_id="admin",
    )
    app_repo.register_worker(
        worker_id=wk_a, tenant_id=tenant_a, runtime_instance_id="inst-a",
        capabilities=["text"], max_capacity=5, heartbeat_ttl_sec=60.0,
    )
    own = app_repo.reserve_agent_session(session_id=sid_a, tenant_id=tenant_a, agent_id=ag_a, worker_id=wk_a, lease_ttl_sec=60.0)
    gen1 = int(own["fencing_generation"])

    app_repo.register_tool_execution(
        tenant_id=tenant_a, tool_execution_id=ex_a, tool_name="t_a",
        arguments={"q": 1}, requires_human_approval=False, session_id=sid_a, agent_id=ag_a,
    )
    app_repo.start_tool_execution_fenced(tenant_a, ex_a)

    # Healthy tenant_b execution must NOT be touched
    ex_b = _uid("exec-b")
    app_repo.register_tool_execution(
        tenant_id=tenant_b, tool_execution_id=ex_b, tool_name="t_b",
        arguments={"q": 2}, requires_human_approval=False,
    )
    app_repo.start_tool_execution_fenced(tenant_b, ex_b)

    # Age worker lease and ex_a heartbeat in DB
    with psycopg.connect(isolated_3d26_db["maint_url"], autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE runtime_workers SET lease_expires_at = %s WHERE worker_id = %s;", (time.time() - 30.0, wk_a))
            cur.execute("UPDATE model_tool_executions SET heartbeat_at = %s WHERE tool_execution_id = %s;", (time.time() - 300.0, ex_a))

    # Ensure MaintenanceRunner runs WITHOUT NEXUS_MASTER_KEK
    monkeypatch.delenv("NEXUS_MASTER_KEK", raising=False)
    runner = MaintenanceRunner(
        MaintenanceRunnerConfig(
            maintenance_mode_enabled=True,
            worker_grace_sec=0.0,
            stale_execution_timeout_sec=60.0,
        ),
        maintenance_db_url=isolated_3d26_db["maint_url"],
    )
    assert runner.health_snapshot()["status"] == "starting"

    with caplog.at_level(logging.INFO):
        res = await runner.run_once()

    assert wk_a in res["reconciled_workers"]
    assert sid_a in res["recovered_sessions"]
    assert any(r["tool_execution_id"] == ex_a for r in res["recovered_executions"])
    assert runner.health_snapshot()["status"] == "healthy"
    assert runner.metrics.reconciled_workers >= 1
    assert runner.metrics.recovered_sessions >= 1
    assert runner.metrics.recovered_tool_executions >= 1

    # Verify fencing generation incremented & old worker rejected
    with pytest.raises(SessionOwnershipError):
        app_repo.renew_agent_session_lease(
            session_id=sid_a, tenant_id=tenant_a, agent_id=ag_a,
            worker_id=wk_a, expected_generation=gen1,
        )

    # Verify ex_a is UNKNOWN (never redispatched) and healthy ex_b remains EXECUTING
    assert app_repo.get_tool_execution_record(tenant_a, ex_a)["status"] == "UNKNOWN"
    assert app_repo.get_tool_execution_record(tenant_b, ex_b)["status"] == "EXECUTING"

    # Verify low-cardinality Prometheus metrics & sanitized logs
    prom = GLOBAL_METRICS.export_prometheus_text()
    assert "nexus_maintenance_cycles_total" in prom
    assert "nexus_maintenance_reconciled_workers_total" in prom
    assert "nexus_maintenance_recovered_sessions_total" in prom
    assert "nexus_maintenance_recovered_executions_total" in prom
    assert "nexus_maintenance_cycle_duration_seconds" in prom
    for val in (tenant_a, sid_a, ex_a, wk_a):
        assert val not in prom
    for rec in caplog.records:
        msg = rec.getMessage()
        assert tenant_a not in msg and ex_a not in msg and sid_a not in msg


@pytest.mark.asyncio
async def test_runner_overlap_timeout_retry_and_graceful_shutdown(isolated_3d26_db) -> None:
    # 1. Timeout + retry -> degraded health
    calls = 0

    def slow_or_fail_executor(cfg: MaintenanceRunnerConfig) -> Dict[str, Any]:
        nonlocal calls
        calls += 1
        time.sleep(0.2)
        return {"examined_count": 0, "reclaimed_count": 0, "skipped_count": 0}

    runner_to = MaintenanceRunner(
        MaintenanceRunnerConfig(
            maintenance_mode_enabled=True,
            operation_timeout_sec=0.05,
            max_retries=1,
            retry_base_delay_sec=0.01,
        ),
        sweep_executor=slow_or_fail_executor,
    )
    with pytest.raises(asyncio.TimeoutError):
        await runner_to.run_once()
    assert calls == 2
    assert runner_to.health_snapshot()["status"] == "degraded"

    # 2. Overlap protection + graceful shutdown during active cycle
    entered = threading.Event()
    release = threading.Event()

    def blocking_executor(cfg: MaintenanceRunnerConfig) -> Dict[str, Any]:
        entered.set()
        release.wait(timeout=5.0)
        return {"examined_count": 1, "reclaimed_count": 0, "skipped_count": 0}

    runner_g = MaintenanceRunner(
        MaintenanceRunnerConfig(maintenance_mode_enabled=True, interval_sec=0.05),
        sweep_executor=blocking_executor,
    )
    loop_task = asyncio.create_task(runner_g.run_forever())
    await asyncio.to_thread(entered.wait, 2.0)

    overlap_res = await runner_g.run_once()
    assert overlap_res["status"] == "skipped_overlap"

    runner_g.request_shutdown()
    release.set()
    await asyncio.wait_for(loop_task, timeout=2.0)
    assert runner_g.metrics.sweeps_completed == 1
    assert runner_g.health_snapshot()["status"] == "healthy"


def _mp_contended_runner_worker(maint_url: str, barrier, out_q) -> None:
    # Hold the global advisory lock in process 1 while process 2 runs run_once()
    with psycopg.connect(maint_url, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(hashtext('nexus:maintenance_runner:global')::bigint);")
            got = cur.fetchone()[0]
        conn.commit()
        out_q.put(bool(got))
        barrier.wait(timeout=10.0)
        barrier.wait(timeout=10.0)
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(hashtext('nexus:maintenance_runner:global')::bigint);")
        conn.commit()


def test_multiprocess_advisory_lock_prevents_concurrent_runners(isolated_3d26_db) -> None:
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    q = ctx.Queue()
    p = ctx.Process(target=_mp_contended_runner_worker, args=(isolated_3d26_db["maint_url"], barrier, q))
    p.start()
    try:
        assert q.get(timeout=5.0) is True
        barrier.wait(timeout=10.0)

        runner = MaintenanceRunner(
            MaintenanceRunnerConfig(maintenance_mode_enabled=True),
            maintenance_db_url=isolated_3d26_db["maint_url"],
        )
        res = asyncio.run(runner.run_once())
        assert res["status"] == "skipped_contended"
        assert runner.metrics.sweeps_skipped_contended == 1

        barrier.wait(timeout=10.0)
    finally:
        p.join(timeout=10.0)
        assert p.exitcode == 0

    # After lock release, a restarted runner succeeds normally
    runner2 = MaintenanceRunner(
        MaintenanceRunnerConfig(maintenance_mode_enabled=True),
        maintenance_db_url=isolated_3d26_db["maint_url"],
    )
    res2 = asyncio.run(runner2.run_once())
    assert res2.get("status") != "skipped_contended"
    assert runner2.health_snapshot()["status"] == "healthy"
