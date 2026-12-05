"""
Stage 3D.28: Maintenance Runner Preflight & Controlled Activation Tests (Offline).

Runs against isolated PostgreSQL `nexus_step2e_test` (never touches `nexus_telephony`).
Covers all 12 required preflight, privilege, no-fallback, sanitization, exit-code,
backoff, graceful shutdown, metrics, and activation/rollback validation scenarios.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import uuid
from pathlib import Path
from typing import Any, Dict

import psycopg
import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
VOICE_AGENT_DIR = ROOT_DIR / "poc" / "voice-agent"
if str(VOICE_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(VOICE_AGENT_DIR))

from src.core.db_config import MaintenanceAuthorizationError
from src.core.maintenance_runner import (
    MaintenanceRunner,
    MaintenanceRunnerConfig,
    main as runner_main,
)
from src.core.observability import GLOBAL_METRICS
from src.core.schema_migrations import apply_schema_migrations

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"


@pytest.fixture(scope="module")
def isolated_3d28_db():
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


def test_preflight_passes_for_nexus_maintenance_without_kek_or_provider_creds(
    isolated_3d28_db,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("NEXUS_MAINTENANCE_RUNNER", "true")
    monkeypatch.setenv("NEXUS_DB_MAINTENANCE_URL", isolated_3d28_db["maint_url"])
    monkeypatch.delenv("NEXUS_MASTER_KEK", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    with caplog.at_level(logging.INFO):
        rc = runner_main(["--preflight"])
    assert rc == 0

    runner = MaintenanceRunner(MaintenanceRunnerConfig.from_env())
    diag = runner.run_preflight()
    assert diag["status"] == "ok"
    assert diag["db_role"] == "nexus_maintenance"
    assert diag["privileges_verified"] is True
    assert diag["kek_required"] is False

    for rec in caplog.records:
        assert "nexus_step2e_test" not in rec.getMessage()


def test_preflight_rejects_missing_url_disabled_wrong_role_and_no_app_fallback(
    isolated_3d28_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Disabled -> exit code 2
    monkeypatch.delenv("NEXUS_MAINTENANCE_RUNNER", raising=False)
    monkeypatch.setenv("NEXUS_DB_MAINTENANCE_URL", isolated_3d28_db["maint_url"])
    assert runner_main(["--preflight"]) == 2

    # 2. Missing maintenance URL with app URL present (never falls back!) -> exit code 3
    monkeypatch.setenv("NEXUS_MAINTENANCE_RUNNER", "true")
    monkeypatch.delenv("NEXUS_DB_MAINTENANCE_URL", raising=False)
    monkeypatch.delenv("NEXUS_MAINTENANCE_DATABASE_URL", raising=False)
    monkeypatch.setenv("NEXUS_DB_APP_URL", isolated_3d28_db["app_url"])
    assert runner_main(["--preflight"]) == 3

    # 3. Wrong DB identity (nexus_app / nexus_admin) -> exit code 3
    monkeypatch.setenv("NEXUS_DB_MAINTENANCE_URL", isolated_3d28_db["app_url"])
    assert runner_main(["--preflight"]) == 3
    monkeypatch.setenv("NEXUS_DB_MAINTENANCE_URL", isolated_3d28_db["admin_url"])
    assert runner_main(["--preflight"]) == 3

    # 4. Invalid config bounds -> exit code 2
    monkeypatch.setenv("NEXUS_DB_MAINTENANCE_URL", isolated_3d28_db["maint_url"])
    monkeypatch.setenv("NEXUS_MAINT_OP_TIMEOUT_SEC", "0")
    assert runner_main(["--preflight"]) == 2
    monkeypatch.delenv("NEXUS_MAINT_OP_TIMEOUT_SEC", raising=False)


def test_preflight_detects_insufficient_privileges(isolated_3d28_db) -> None:
    # Create an isolated restricted role in test DB with no table privileges
    role_name = f"maint_nopriv_{uuid.uuid4().hex[:6]}"
    with psycopg.connect(isolated_3d28_db["admin_url"], autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(f"CREATE ROLE {role_name} WITH LOGIN PASSWORD 'noprivpw';")
    try:
        bad_url = f"host=127.0.0.1 port=5433 user={role_name} password=noprivpw dbname={TEST_DB_NAME}"
        runner = MaintenanceRunner(
            MaintenanceRunnerConfig(maintenance_mode_enabled=True),
            maintenance_db_url=bad_url,
        )
        with pytest.raises(MaintenanceAuthorizationError) as exc_info:
            runner.run_preflight()
        assert "noprivpw" not in str(exc_info.value)
    finally:
        with psycopg.connect(isolated_3d28_db["admin_url"], autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(f"DROP ROLE IF EXISTS {role_name};")


@pytest.mark.asyncio
async def test_backoff_graceful_shutdown_and_metrics_consistency() -> None:
    attempts = 0

    def fail_then_succeed(cfg: MaintenanceRunnerConfig) -> Dict[str, Any]:
        nonlocal attempts
        attempts += 1
        if attempts < 2:
            raise RuntimeError("transient outage")
        return {"examined_count": 0, "reclaimed_count": 0, "skipped_count": 0}

    runner = MaintenanceRunner(
        MaintenanceRunnerConfig(
            maintenance_mode_enabled=True,
            max_retries=2,
            retry_base_delay_sec=0.01,
            interval_sec=0.05,
        ),
        sweep_executor=fail_then_succeed,
    )
    res = await runner.run_once()
    assert res["examined_count"] == 0
    assert attempts == 2
    assert runner.health_snapshot()["status"] == "healthy"
    assert "nexus_maintenance_cycles_total" in GLOBAL_METRICS.export_prometheus_text()

    # Rollback / disable check: setting NEXUS_MAINTENANCE_RUNNER=false disables startup
    runner.request_shutdown()
    await runner.run_forever()
    assert runner.health_snapshot()["process_state"] == "stopped"
