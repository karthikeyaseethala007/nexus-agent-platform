"""
Stage 3F.3 — Real PostgreSQL-Backed Multi-Agent Integration Tests.

Connects ONLY to an isolated scratch PostgreSQL 16 instance on 127.0.0.1:5433
(database `nexus_integration_test`) via `NEXUS_DB_TEST_URL` (nexus_app) and
`NEXUS_DB_TEST_MAINT_URL` (nexus_maintenance).
Never falls back to operational Nexus databases.
"""

from __future__ import annotations

import os
import time
from typing import Any, Dict, Tuple
from urllib.parse import urlparse

import pytest

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None  # type: ignore

from src.core.agent_library import AgentLibraryCatalog, AgentLibraryImporter
from src.core.agent_workspace import AgentMemoryStore, AgentTaskScheduler
from src.core.model_persistence import (
    AgentConflictError,
    AmbiguousToolExecutionError,
    ConcurrentToolExecutionError,
    InvalidStateTransitionError,
    PostgresModelRepository,
)
from src.core.multi_agent import DelegationError, DelegationStatus, MultiAgentOrchestrator, SpecialistOutput


def _assert_isolated_scratch_url(url: str, label: str) -> str:
    from src.core.db_config import assert_isolated_test_db_url
    return assert_isolated_test_db_url(url, label=label)


def _get_test_urls() -> Tuple[str, str]:
    app_url = os.environ.get("NEXUS_DB_TEST_URL", "").strip()
    maint_url = os.environ.get("NEXUS_DB_TEST_MAINT_URL", "").strip()
    if not app_url or not maint_url:
        pytest.skip("NEXUS_DB_TEST_URL / NEXUS_DB_TEST_MAINT_URL not configured for scratch PostgreSQL.")
    return (
        _assert_isolated_scratch_url(app_url, "NEXUS_DB_TEST_URL"),
        _assert_isolated_scratch_url(maint_url, "NEXUS_DB_TEST_MAINT_URL"),
    )


_EPHEMERAL_TEST_KEK = os.urandom(32)


@pytest.fixture(scope="module")
def pg_repos() -> Tuple[PostgresModelRepository, PostgresModelRepository]:
    if psycopg is None:
        pytest.skip("psycopg is not installed.")
    app_url, maint_url = _get_test_urls()
    from src.core.db_config import assert_scratch_db_marker_on_connection
    with psycopg.connect(app_url, autocommit=True) as app_conn:
        assert_scratch_db_marker_on_connection(app_conn)
    with psycopg.connect(maint_url, autocommit=True) as maint_conn:
        assert_scratch_db_marker_on_connection(maint_conn)
    app_repo = PostgresModelRepository(app_url, master_kek=_EPHEMERAL_TEST_KEK)
    maint_repo = PostgresModelRepository.for_maintenance_only(maint_url)
    assert app_repo.health_check() is True
    try:
        yield app_repo, maint_repo
    finally:
        for repo in (app_repo, maint_repo):
            pool = getattr(repo, "_pool", None)
            if pool is not None and hasattr(pool, "close"):
                pool.close()


def test_01_rls_and_least_privilege_roles_enforced(pg_repos: Tuple[PostgresModelRepository, PostgresModelRepository]) -> None:
    app_repo, _ = pg_repos
    with app_repo._get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT rolname, rolsuper, rolcreatedb, rolcreaterole, rolbypassrls
                FROM pg_roles
                WHERE rolname IN ('nexus_app', 'nexus_maintenance')
                ORDER BY rolname;
                """
            )
            rows = {r[0]: r[1:] for r in cur.fetchall()}
            assert "nexus_app" in rows and "nexus_maintenance" in rows
            for role_name, flags in rows.items():
                assert flags == (False, False, False, False), f"Role {role_name} has excess privileges: {flags}"

            cur.execute(
                """
                SELECT relname, relrowsecurity
                FROM pg_class
                WHERE relname IN ('control_agents', 'model_tool_executions', 'model_usage_ledger')
                ORDER BY relname;
                """
            )
            rls_map = {r[0]: bool(r[1]) for r in cur.fetchall()}
            assert rls_map == {
                "control_agents": True,
                "model_tool_executions": True,
                "model_usage_ledger": True,
            }


def test_02_agent_catalog_create_update_reload_and_rls_isolation(
    pg_repos: Tuple[PostgresModelRepository, PostgresModelRepository],
) -> None:
    app_repo, _ = pg_repos
    importer = AgentLibraryImporter(allowed_tools_allowlist={"read_docs"})
    cat1 = AgentLibraryCatalog(model_repo=app_repo)

    report = importer.import_batch(
        tenant_id="pg-tenant-a",
        definitions=[
            {
                "id": "pg-sql-agent",
                "name": "PG SQL Agent",
                "description": "Writes read-only SQL.",
                "system_prompt": "Always use read-only queries.",
                "tools": ["read_docs"],
                "source_ref": "pg-test/sql.md",
            }
        ],
    )
    assert cat1.register_import(report) == 1

    # Restart simulation: fresh catalog loads from PostgreSQL
    cat2 = AgentLibraryCatalog(model_repo=app_repo)
    assert cat2.load_from_repo(tenant_id="pg-tenant-a") >= 1
    reloaded = cat2.get(tenant_id="pg-tenant-a", agent_id="pg-sql-agent")
    assert reloaded is not None
    assert reloaded.enabled is False
    assert reloaded.source_ref == "pg-test/sql.md"

    # RLS isolation: tenant-b cannot see tenant-a's agent
    assert app_repo.get_agent("pg-tenant-b", "pg-sql-agent") is None

    # Optimistic concurrency conflict on stale expected_version
    with pytest.raises(AgentConflictError):
        cat2.activate_agent(
            tenant_id="pg-tenant-a",
            agent_id="pg-sql-agent",
            model_id="openrouter/gpt-4o-mini",
            expected_version=999,
        )

    activated = cat2.activate_agent(
        tenant_id="pg-tenant-a",
        agent_id="pg-sql-agent",
        model_id="openrouter/gpt-4o-mini",
    )
    assert activated["enabled"] is True


def test_03_agent_memory_crud_ttl_and_voice_config_preservation(
    pg_repos: Tuple[PostgresModelRepository, PostgresModelRepository],
) -> None:
    app_repo, _ = pg_repos
    mem1 = AgentMemoryStore(model_repo=app_repo)

    mem1.put(tenant_id="pg-tenant-a", agent_id="pg-sql-agent", key="schema_hint", value="public")
    mem1.put(tenant_id="pg-tenant-a", agent_id="pg-sql-agent", key="short_lived", value="tmp", ttl_seconds=0.05)
    time.sleep(0.08)

    # Unrelated update_agent call must preserve voice_config["agent_memory"]
    updated = app_repo.update_agent(
        "pg-tenant-a",
        "pg-sql-agent",
        {"voice_config": {"voice_enabled": False, "custom_tag": "preserved"}},
    )
    assert updated["voice_config"]["custom_tag"] == "preserved"
    assert "agent_memory" in updated["voice_config"]

    mem2 = AgentMemoryStore(model_repo=app_repo)
    assert mem2.get(tenant_id="pg-tenant-a", agent_id="pg-sql-agent", key="schema_hint").value == "public"
    assert mem2.get(tenant_id="pg-tenant-a", agent_id="pg-sql-agent", key="short_lived") is None
    assert len(mem2.list_entries(tenant_id="pg-tenant-a", agent_id="pg-sql-agent")) == 1

    # Tenant-b isolated from tenant-a memory
    assert mem2.get(tenant_id="pg-tenant-b", agent_id="pg-sql-agent", key="schema_hint") is None

    assert mem2.delete(tenant_id="pg-tenant-a", agent_id="pg-sql-agent", key="schema_hint") is True
    assert mem2.get(tenant_id="pg-tenant-a", agent_id="pg-sql-agent", key="schema_hint") is None


def test_04_transaction_rollback_on_failure(pg_repos: Tuple[PostgresModelRepository, PostgresModelRepository]) -> None:
    app_repo, _ = pg_repos
    with pytest.raises(RuntimeError, match="forced_rollback"):
        with app_repo.tenant_context("pg-tenant-a") as cur:
            cur.execute(
                """
                INSERT INTO control_agents
                (tenant_id, agent_id, name, system_prompt, model_id, credential_mode, voice_config, enabled, revoked, version, created_at, updated_at)
                VALUES ('pg-tenant-a', 'pg-rollback-agent', 'RB', 'p', 'm', 'CENTRAL', '{}', TRUE, FALSE, 1, 1.0, 1.0);
                """
            )
            raise RuntimeError("forced_rollback")

    assert app_repo.get_agent("pg-tenant-a", "pg-rollback-agent") is None


def test_05_concurrent_fencing_and_maintenance_unknown_recovery(
    pg_repos: Tuple[PostgresModelRepository, PostgresModelRepository],
) -> None:
    app_repo, maint_repo = pg_repos
    app_url, _ = _get_test_urls()
    from src.core.db_config import assert_scratch_db_marker_on_connection
    with psycopg.connect(app_url, autocommit=True) as conn:
        assert_scratch_db_marker_on_connection(conn)
    second_conn_repo = PostgresModelRepository(app_url, master_kek=_EPHEMERAL_TEST_KEK)

    try:
        sched1 = AgentTaskScheduler(model_repo=app_repo)
        sched2 = AgentTaskScheduler(model_repo=second_conn_repo)

        t1 = sched1.submit_background_task(
            tenant_id="pg-tenant-a",
            agent_id="pg-sql-agent",
            idempotency_key="pg-fence-1",
        )

        # First connection acquires fenced execution
        nonce = app_repo.start_tool_execution_fenced("pg-tenant-a", t1.task_id)

        # Second independent connection cannot claim or re-submit
        with pytest.raises(ConcurrentToolExecutionError):
            second_conn_repo.start_tool_execution_fenced("pg-tenant-a", t1.task_id)
        with pytest.raises(ConcurrentToolExecutionError):
            sched2.submit_background_task(
                tenant_id="pg-tenant-a",
                agent_id="pg-sql-agent",
                idempotency_key="pg-fence-1",
            )

        # Age heartbeat so maintenance runner marks it UNKNOWN
        with app_repo.tenant_context("pg-tenant-a") as cur:
            cur.execute(
                "UPDATE model_tool_executions SET heartbeat_at = %s, updated_at = %s WHERE tool_execution_id = %s;",
                (time.time() - 300.0, time.time() - 300.0, t1.task_id),
            )

        recovered = maint_repo.recover_stale_executions(stale_timeout_sec=60.0, tenant_id="pg-tenant-a")
        assert any(r.get("tool_execution_id") == t1.task_id for r in recovered)

        # Stale worker commit with old nonce fails
        with pytest.raises((ConcurrentToolExecutionError, InvalidStateTransitionError)):
            app_repo.commit_tool_execution("pg-tenant-a", t1.task_id, {"late": True}, expected_nonce=nonce)

        # UNKNOWN blocks redispatch
        with pytest.raises(AmbiguousToolExecutionError):
            sched2.submit_background_task(
                tenant_id="pg-tenant-a",
                agent_id="pg-sql-agent",
                idempotency_key="pg-fence-1",
            )
    finally:
        pool = getattr(second_conn_repo, "_pool", None)
        if pool is not None and hasattr(pool, "close"):
            pool.close()


@pytest.mark.asyncio
async def test_06_multi_agent_delegation_persistence_and_unknown_guard(
    pg_repos: Tuple[PostgresModelRepository, PostgresModelRepository],
) -> None:
    app_repo, _ = pg_repos
    app_repo.create_agent(
        "pg-tenant-a",
        {
            "agent_id": "pg-parent",
            "name": "PG Parent",
            "model_id": "openrouter/gpt-4o-mini",
            "credential_mode": "CENTRAL",
            "system_prompt": "Parent coordinator",
            "enabled": True,
        },
    )

    calls = 0

    async def _exec(cfg, prompt, ctx):
        nonlocal calls
        calls += 1
        return SpecialistOutput(summary="pg-verified", evidence=["row:1"], tokens_used=42, cost_usd=0.001)

    orch1 = MultiAgentOrchestrator(model_repo=app_repo, specialist_executor=_exec)
    res1 = await orch1.delegate_task(
        tenant_id="pg-tenant-a",
        parent_agent_id="pg-parent",
        specialist_agent_id="pg-sql-agent",
        task_prompt="Summarize tables",
        idempotency_key="pg-del-1",
    )
    assert res1.status == DelegationStatus.COMPLETED
    assert calls == 1

    # Restarted orchestrator reconstructs from PostgreSQL without re-executing
    orch2 = MultiAgentOrchestrator(model_repo=app_repo, specialist_executor=_exec)
    res2 = await orch2.delegate_task(
        tenant_id="pg-tenant-a",
        parent_agent_id="pg-parent",
        specialist_agent_id="pg-sql-agent",
        task_prompt="Summarize tables",
        idempotency_key="pg-del-1",
    )
    assert res2.status == DelegationStatus.COMPLETED
    assert res2.specialist_output.summary == "pg-verified"
    assert calls == 1

    # Timeout -> UNKNOWN persisted in PostgreSQL -> blocks re-dispatch
    async def _hang(cfg, prompt, ctx):
        import asyncio
        await asyncio.sleep(0.4)
        return SpecialistOutput(summary="never", evidence=["x"])

    orch3 = MultiAgentOrchestrator(model_repo=app_repo, specialist_executor=_hang)
    unk = await orch3.delegate_task(
        tenant_id="pg-tenant-a",
        parent_agent_id="pg-parent",
        specialist_agent_id="pg-sql-agent",
        task_prompt="Hang",
        idempotency_key="pg-del-hang",
        timeout_seconds=0.1,
    )
    assert unk.status == DelegationStatus.UNKNOWN

    with pytest.raises(DelegationError, match="UNKNOWN"):
        await orch3.delegate_task(
            tenant_id="pg-tenant-a",
            parent_agent_id="pg-parent",
            specialist_agent_id="pg-sql-agent",
            task_prompt="Hang",
            idempotency_key="pg-del-hang",
        )
