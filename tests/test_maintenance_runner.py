"""
Tests for the Dedicated Production MaintenanceRunner (Session Lease Recovery).
"""

from __future__ import annotations

import asyncio
import secrets
import threading
import uuid
import psycopg
import pytest

from src.core.auth import PrincipalAuthenticator
from src.core.db_config import MaintenanceAuthorizationError
from src.core.maintenance_runner import (
    MaintenanceRunner,
    MaintenanceRunnerConfig,
    MaintenanceRunnerModeError,
)
from src.core.model_persistence import PostgresModelRepository, SessionOwnershipError
from src.core.schema_migrations import apply_schema_migrations


def _expire_lease_in_db(migration_url: str, session_id: str, seconds_ago: float) -> None:
    with psycopg.connect(migration_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE agent_session_ownership
                SET lease_expires_at = EXTRACT(EPOCH FROM clock_timestamp()) - %s
                WHERE session_id = %s;
                """,
                (float(seconds_ago), session_id),
            )


def test_09_refuses_to_run_in_application_or_test_mode():
    cfg = MaintenanceRunnerConfig(maintenance_mode_enabled=False)
    with pytest.raises(MaintenanceRunnerModeError):
        MaintenanceRunner(cfg)


@pytest.mark.asyncio
async def test_01_03_periodic_invocation_and_graceful_shutdown():
    count = 0
    runner_ref: dict[str, MaintenanceRunner] = {}

    def _exec(cfg):
        nonlocal count
        count += 1
        if count >= 2:
            runner_ref["r"].request_shutdown()
        return {"examined_count": 1, "reclaimed_count": 1, "skipped_count": 0, "reclaimed": []}

    cfg = MaintenanceRunnerConfig(
        maintenance_mode_enabled=True,
        interval_sec=0.02,
        retry_base_delay_sec=0.0,
    )
    runner = MaintenanceRunner(cfg, sweep_executor=_exec)
    runner_ref["r"] = runner
    await runner.run_forever()

    assert count == 2
    snap = runner.metrics.snapshot()
    assert snap["sweeps_started"] == 2
    assert snap["sweeps_completed"] == 2
    assert snap["reservations_reclaimed"] == 2
    assert snap["last_successful_sweep_at"] is not None


@pytest.mark.asyncio
async def test_02_no_overlapping_sweeps():
    entered = threading.Event()
    release = threading.Event()

    def _slow_exec(cfg):
        entered.set()
        release.wait(timeout=2.0)
        return {"examined_count": 0, "reclaimed_count": 0, "skipped_count": 0, "reclaimed": []}

    cfg = MaintenanceRunnerConfig(maintenance_mode_enabled=True, retry_base_delay_sec=0.0)
    runner = MaintenanceRunner(cfg, sweep_executor=_slow_exec)

    t1 = asyncio.create_task(runner.run_once())
    await asyncio.to_thread(entered.wait, 2.0)
    res2 = await runner.run_once()
    assert res2 == {"status": "skipped_overlap"}
    assert runner.metrics.sweeps_skipped_overlap == 1

    release.set()
    await t1
    assert runner.metrics.sweeps_completed == 1


@pytest.mark.asyncio
async def test_04_06_bounded_retries_and_db_outage_recovery():
    attempts = 0
    fail_mode = True

    def _flaky_exec(cfg):
        nonlocal attempts
        attempts += 1
        if fail_mode:
            raise ConnectionError("Transient DB outage")
        return {"examined_count": 2, "reclaimed_count": 1, "skipped_count": 1, "reclaimed": []}

    cfg = MaintenanceRunnerConfig(
        maintenance_mode_enabled=True,
        max_retries=2,
        retry_base_delay_sec=0.01,
    )
    runner = MaintenanceRunner(cfg, sweep_executor=_flaky_exec)

    with pytest.raises(ConnectionError):
        await runner.run_once()
    assert attempts == 3  # 1 initial + 2 retries
    assert runner.metrics.db_failures == 3
    assert runner.metrics.consecutive_failed_sweeps == 1

    # DB recovers -> next sweep succeeds and resets consecutive_failed_sweeps
    fail_mode = False
    await runner.run_once()
    assert runner.metrics.consecutive_failed_sweeps == 0
    assert runner.metrics.sweeps_completed == 1
    assert runner.metrics.reservations_examined == 2
    assert runner.metrics.reservations_reclaimed == 1
    assert runner.metrics.reservations_skipped == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_05_maintenance_role_authorization_failure_fails_closed(migration_url, runtime_url):
    apply_schema_migrations(migration_url)
    # Using nexus_app runtime_url for maintenance runner MUST fail closed (requires nexus_maintenance)
    cfg = MaintenanceRunnerConfig(
        maintenance_mode_enabled=True,
        max_retries=2,
        retry_base_delay_sec=0.01,
    )
    runner = MaintenanceRunner(cfg, maintenance_db_url=runtime_url)
    with pytest.raises(MaintenanceAuthorizationError):
        await runner.run_forever()
    # Permanent auth failure must NOT retry
    assert runner.metrics.auth_failures == 1
    assert runner.metrics.db_failures == 0
    assert runner.metrics.consecutive_failed_sweeps == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_07_08_10_batch_size_idempotency_and_crash_recovery(migration_url, runtime_url, maintenance_url):
    apply_schema_migrations(migration_url)
    # Drain any pre-existing expired RESERVED rows from earlier test runs
    await MaintenanceRunner(
        MaintenanceRunnerConfig(maintenance_mode_enabled=True, grace_period_sec=5.0, batch_size=500),
        maintenance_db_url=maintenance_url,
    ).run_once()
    app_repo = PostgresModelRepository(
        runtime_url,
        master_kek=secrets.token_bytes(32),
        authenticator=PrincipalAuthenticator(),
    )
    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-mr-{suffix}"
    agent_id = f"agent-{suffix}"
    app_repo.upsert_agent(
        tenant,
        {"agent_id": agent_id, "name": "A", "model_id": "test/model", "credential_mode": "TENANT", "enabled": True},
    )

    sids = [f"sid-mr-{i}-{suffix}" for i in range(3)]
    for sid in sids:
        app_repo.reserve_agent_session(
            session_id=sid,
            tenant_id=tenant,
            agent_id=agent_id,
            worker_id=f"worker-dead-{sid}",
            require_active_agent=True,
            lease_ttl_sec=10.0,
        )
        _expire_lease_in_db(migration_url, sid, seconds_ago=60.0)

    cfg = MaintenanceRunnerConfig(
        maintenance_mode_enabled=True,
        grace_period_sec=5.0,
        batch_size=2,
        retry_base_delay_sec=0.01,
    )
    runner = MaintenanceRunner(cfg, maintenance_db_url=maintenance_url)

    # First sweep: batch_size=2 reclaims at most 2
    res1 = await runner.run_once()
    assert res1["reclaimed_count"] == 2
    assert runner.metrics.reservations_reclaimed == 2

    # Second sweep: reclaims remaining 1 (at least)
    res2 = await runner.run_once()
    assert res2["reclaimed_count"] >= 1

    # Third sweep: idempotent (0 reclaimed for our tenant's sids)
    res3 = await runner.run_once()
    assert res3["reclaimed_count"] == 0

    # All 3 crashed sessions are RECLAIMED and stale workers cannot activate
    for sid in sids:
        rec = app_repo.get_agent_session_ownership(session_id=sid, tenant_id=tenant)
        assert rec is not None and rec["lifecycle_state"] == "RECLAIMED"
        assert rec["fencing_generation"] == 2
        with pytest.raises(SessionOwnershipError):
            app_repo.activate_agent_session(
                session_id=sid,
                tenant_id=tenant,
                agent_id=agent_id,
                worker_id=f"worker-dead-{sid}",
                expected_generation=1,
            )
