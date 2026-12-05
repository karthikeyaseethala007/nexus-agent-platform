"""
Stage 3D.27: Maintenance Runner Operational Integration and Readiness Tests (Offline).

Runs against isolated PostgreSQL `nexus_step2e_test` (never touches `nexus_telephony`).
Covers all 13 required supervision, startup-validation, exit-code, SIGTERM,
DB disconnect/reconnect, duplicate-process, health-state, and sanitization scenarios.
"""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import signal
import subprocess
import sys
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
    main as runner_main,
)
from src.core.model_persistence import PostgresModelRepository
from src.core.schema_migrations import apply_schema_migrations

TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"

SIGNING_KEY = "stage3d27-test-signing-key-at-least-32-bytes!"
MASTER_KEK_STR = "0123456789abcdef0123456789abcdef"


@pytest.fixture(scope="module")
def isolated_3d27_db():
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


def test_startup_validation_and_exit_codes(isolated_3d27_db, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Missing enable flag -> exit code 2
    monkeypatch.delenv("NEXUS_MAINTENANCE_RUNNER", raising=False)
    monkeypatch.delenv("NEXUS_DB_MAINTENANCE_URL", raising=False)
    monkeypatch.delenv("NEXUS_MAINTENANCE_DATABASE_URL", raising=False)
    assert runner_main() == 2

    # 2. Invalid scheduling config -> exit code 2
    monkeypatch.setenv("NEXUS_MAINTENANCE_RUNNER", "true")
    monkeypatch.setenv("NEXUS_MAINT_INTERVAL_SEC", "-5")
    assert runner_main() == 2
    monkeypatch.delenv("NEXUS_MAINT_INTERVAL_SEC", raising=False)

    # 3. Missing maintenance DB URL (even if app URL is set, never falls back) -> exit code 3
    monkeypatch.setenv("NEXUS_DB_APP_URL", isolated_3d27_db["app_url"])
    assert runner_main() == 3

    # 4. Wrong DB role (nexus_app in NEXUS_DB_MAINTENANCE_URL) -> exit code 3
    monkeypatch.setenv("NEXUS_DB_MAINTENANCE_URL", isolated_3d27_db["app_url"])
    assert runner_main() == 3


def test_subprocess_sigterm_graceful_shutdown_returns_zero(isolated_3d27_db) -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(VOICE_AGENT_DIR)
    env["NEXUS_MAINTENANCE_RUNNER"] = "true"
    env["NEXUS_DB_MAINTENANCE_URL"] = isolated_3d27_db["maint_url"]
    env["NEXUS_MAINT_INTERVAL_SEC"] = "30"
    env.pop("NEXUS_MASTER_KEK", None)

    proc = subprocess.Popen(
        [sys.executable, "-m", "src.core.maintenance_runner"],
        cwd=str(VOICE_AGENT_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # Wait briefly for startup + initial sweep, then send SIGTERM
        time.sleep(0.5)
        assert proc.poll() is None
        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=10.0)
        assert rc == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


@pytest.mark.asyncio
async def test_health_transitions_db_disconnect_reconnect_and_sanitization() -> None:
    attempt = 0

    def flaky_executor(cfg: MaintenanceRunnerConfig) -> Dict[str, Any]:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            raise ConnectionError("postgresql://nexus_maintenance:supersecret@127.0.0.1:5433/db failed")
        return {"examined_count": 0, "reclaimed_count": 0, "skipped_count": 0}

    runner = MaintenanceRunner(
        MaintenanceRunnerConfig(maintenance_mode_enabled=True, max_retries=0),
        sweep_executor=flaky_executor,
    )
    h0 = runner.health_snapshot()
    assert h0["status"] == "starting"
    assert h0["db_connected"] is None
    assert h0["last_cycle_outcome"] == "none"

    with pytest.raises(ConnectionError):
        await runner.run_once()
    h1 = runner.health_snapshot()
    assert h1["status"] == "degraded"
    assert h1["db_connected"] is False
    assert h1["last_cycle_outcome"] == "failed"
    assert h1["last_failure_category"] == "ConnectionError"
    assert h1["consecutive_failure_count"] == 1
    assert "supersecret" not in str(h1)

    # Next cycle reconnects & succeeds
    await runner.run_once()
    h2 = runner.health_snapshot()
    assert h2["status"] == "healthy"
    assert h2["db_connected"] is True
    assert h2["last_cycle_outcome"] == "completed"
    assert h2["last_failure_category"] is None
    assert h2["consecutive_failure_count"] == 0


def _mp_supervised_runner(maint_url: str, barrier, out_q) -> None:
    barrier.wait(timeout=10.0)
    runner = MaintenanceRunner(
        MaintenanceRunnerConfig(maintenance_mode_enabled=True, stale_execution_timeout_sec=10.0),
        maintenance_db_url=maint_url,
    )
    res = asyncio.run(runner.run_once())
    out_q.put((res.get("status", "ok"), len(res.get("recovered_executions", []))))


def test_duplicate_supervised_processes_and_unknown_preservation(isolated_3d27_db) -> None:
    auth = PrincipalAuthenticator(signing_key=SIGNING_KEY, revocation_store=InMemoryJTIRevocationStore())
    app_repo = PostgresModelRepository(
        pg_uri=isolated_3d27_db["app_url"],
        maintenance_pg_uri=isolated_3d27_db["maint_url"],
        master_kek=MASTER_KEK_STR.encode("utf-8"),
        authenticator=auth,
        use_pool=False,
    )
    tenant = _uid("t-3d27-mp")
    ex_id = _uid("exec-3d27")
    app_repo.register_tool_execution(
        tenant_id=tenant, tool_execution_id=ex_id, tool_name="t_mp",
        arguments={"x": 1}, requires_human_approval=False,
    )
    app_repo.start_tool_execution_fenced(tenant, ex_id)
    with psycopg.connect(isolated_3d27_db["maint_url"], autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE model_tool_executions SET heartbeat_at = %s WHERE tool_execution_id = %s;", (time.time() - 300.0, ex_id))

    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    q = ctx.Queue()
    p1 = ctx.Process(target=_mp_supervised_runner, args=(isolated_3d27_db["maint_url"], barrier, q))
    p2 = ctx.Process(target=_mp_supervised_runner, args=(isolated_3d27_db["maint_url"], barrier, q))
    p1.start()
    p2.start()
    p1.join(timeout=15.0)
    p2.join(timeout=15.0)
    assert p1.exitcode == 0 and p2.exitcode == 0

    r1, r2 = q.get(timeout=2.0), q.get(timeout=2.0)
    # Exactly 1 recovery across both processes; UNKNOWN never redispatched
    assert (r1[1] + r2[1]) == 1
    assert app_repo.get_tool_execution_record(tenant, ex_id)["status"] == "UNKNOWN"
