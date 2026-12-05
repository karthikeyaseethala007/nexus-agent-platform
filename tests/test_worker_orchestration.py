"""
Agent Runtime Orchestration & Worker Coordination Tests.
Covers worker registry, DB-time heartbeats, capacity-bounded atomic assignment,
drain mode, stale-worker/session reconciliation, RLS isolation, and control-plane API.
"""

from __future__ import annotations

import asyncio
import secrets
import uuid
import psycopg
import pytest
from fastapi.testclient import TestClient

from conftest import mint_test_principal_token
from src.core.auth import PrincipalAuthenticator
from src.core.livekit_worker import WorkerCoordinator
from src.core.model_manager import (
    ExecutionMode,
    ModelLifecycle,
    ModelManager,
    ModelMetadata,
    ModelPricing,
    ProviderType,
)
from src.core.model_persistence import (
    PostgresModelRepository,
    SessionOwnershipError,
    WorkerCapacityError,
    WorkerRegistryError,
)
from src.core.schema_migrations import apply_schema_migrations
from src.web.server import ControlPlaneDependencies, create_control_plane_app


def _expire_worker_lease_in_db(migration_url: str, worker_id: str, seconds_ago: float) -> None:
    with psycopg.connect(migration_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE runtime_workers
                SET lease_expires_at = EXTRACT(EPOCH FROM clock_timestamp()) - %s
                WHERE worker_id = %s;
                """,
                (float(seconds_ago), worker_id),
            )


@pytest.mark.integration
def test_01_02_08_09_worker_registration_heartbeat_restart_and_rls_pool(migration_url, runtime_url):
    apply_schema_migrations(migration_url)
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=PrincipalAuthenticator())
    suffix = uuid.uuid4().hex[:8]
    tenant_a = f"tenant-wa-{suffix}"
    tenant_b = f"tenant-wb-{suffix}"
    wid = f"worker-{suffix}"

    w1 = repo.register_worker(
        worker_id=wid,
        tenant_id=tenant_a,
        runtime_instance_id="inst-1",
        capabilities=["voice", "mcp"],
        max_capacity=4,
        heartbeat_ttl_sec=20.0,
    )
    assert w1["lifecycle_state"] == "HEALTHY"
    assert w1["version"] == 1

    # Idempotent same-instance re-registration
    w1_dup = repo.register_worker(
        worker_id=wid,
        tenant_id=tenant_a,
        runtime_instance_id="inst-1",
        capabilities=["voice", "mcp"],
        max_capacity=4,
    )
    assert w1_dup["runtime_instance_id"] == "inst-1"

    # Cross-tenant duplicate worker_id rejected and invisible under RLS
    with pytest.raises(WorkerRegistryError):
        repo.register_worker(worker_id=wid, tenant_id=tenant_b, runtime_instance_id="inst-b")
    assert repo.list_workers(tenant_b) == []

    # Heartbeat renewal advances lease_expires_at; pool reuse back to tenant_a works
    hb = repo.heartbeat_worker(worker_id=wid, tenant_id=tenant_a, runtime_instance_id="inst-1", heartbeat_ttl_sec=60.0)
    assert hb["lease_expires_at"] > w1["lease_expires_at"]

    # Restart with new runtime_instance_id increments version and restores HEALTHY
    repo.transition_worker_state(worker_id=wid, tenant_id=tenant_a, target_state="STOPPED", runtime_instance_id="inst-1")
    with pytest.raises(WorkerRegistryError):
        repo.heartbeat_worker(worker_id=wid, tenant_id=tenant_a, runtime_instance_id="inst-1")
    w_restarted = repo.register_worker(
        worker_id=wid,
        tenant_id=tenant_a,
        runtime_instance_id="inst-2",
        capabilities=["voice", "mcp"],
        max_capacity=4,
    )
    assert w_restarted["lifecycle_state"] == "HEALTHY"
    assert w_restarted["version"] == 3


@pytest.mark.integration
@pytest.mark.asyncio
async def test_03_04_05_06_10_concurrent_capacity_drain_revocation_and_rollback(migration_url, runtime_url):
    apply_schema_migrations(migration_url)
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=PrincipalAuthenticator())
    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-cap-{suffix}"
    agent_id = f"agent-{suffix}"
    wid = f"worker-cap-{suffix}"

    repo.upsert_agent(tenant, {"agent_id": agent_id, "name": "A", "model_id": "m", "credential_mode": "TENANT", "enabled": True})
    repo.register_worker(worker_id=wid, tenant_id=tenant, runtime_instance_id="inst-1", max_capacity=2)

    async def _assign(idx: int):
        return await asyncio.to_thread(
            repo.assign_session_to_worker,
            session_id=f"sid-cap-{idx}-{suffix}",
            tenant_id=tenant,
            agent_id=agent_id,
        )

    results = await asyncio.gather(*[_assign(i) for i in range(4)], return_exceptions=True)
    ok = [r for r in results if isinstance(r, dict)]
    cap_err = [r for r in results if isinstance(r, WorkerCapacityError)]
    assert len(ok) == 2
    assert len(cap_err) == 2

    # Partial failure rollback: duplicate session_id must NOT increment active_sessions
    repo.release_worker_session(session_id=ok[0]["session_id"], tenant_id=tenant, agent_id=agent_id, worker_id=wid)
    before = repo.list_workers(tenant)[0]["active_sessions"]
    assert before == 1
    with pytest.raises(SessionOwnershipError):
        repo.assign_session_to_worker(session_id=ok[1]["session_id"], tenant_id=tenant, agent_id=agent_id)
    assert repo.list_workers(tenant)[0]["active_sessions"] == 1

    # Draining worker receives no new sessions
    coord = WorkerCoordinator(worker_id=wid, tenant_id=tenant, model_repo=repo, runtime_instance_id="inst-1")
    coord.begin_drain()
    with pytest.raises(WorkerCapacityError):
        repo.assign_session_to_worker(session_id=f"sid-drain-{suffix}", tenant_id=tenant, agent_id=agent_id)

    # Revoked agent cannot be assigned even if another healthy worker exists
    wid2 = f"worker-cap2-{suffix}"
    repo.register_worker(worker_id=wid2, tenant_id=tenant, runtime_instance_id="inst-2", max_capacity=5)
    repo.revoke_agent(tenant, agent_id, reason="Revoked")
    with pytest.raises(SessionOwnershipError, match="disabled or revoked"):
        repo.assign_session_to_worker(session_id=f"sid-rev-{suffix}", tenant_id=tenant, agent_id=agent_id)


@pytest.mark.integration
def test_07_worker_crash_and_stale_session_reconciliation(migration_url, runtime_url, maintenance_url):
    apply_schema_migrations(migration_url)
    repo = PostgresModelRepository(
        runtime_url,
        master_kek=secrets.token_bytes(32),
        maintenance_pg_uri=maintenance_url,
        authenticator=PrincipalAuthenticator(),
    )
    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-recw-{suffix}"
    agent_id = f"agent-{suffix}"
    w_dead = f"worker-dead-{suffix}"
    w_live = f"worker-live-{suffix}"

    repo.upsert_agent(tenant, {"agent_id": agent_id, "name": "A", "model_id": "m", "credential_mode": "TENANT", "enabled": True})
    repo.register_worker(worker_id=w_dead, tenant_id=tenant, runtime_instance_id="inst-d", max_capacity=4)
    repo.register_worker(worker_id=w_live, tenant_id=tenant, runtime_instance_id="inst-l", max_capacity=4)

    s_dead_res = repo.assign_session_to_worker(session_id=f"sid-dr-{suffix}", tenant_id=tenant, agent_id=agent_id, worker_id=w_dead)
    s_dead_act = repo.assign_session_to_worker(session_id=f"sid-da-{suffix}", tenant_id=tenant, agent_id=agent_id, worker_id=w_dead)
    repo.activate_agent_session(session_id=s_dead_act["session_id"], tenant_id=tenant, agent_id=agent_id, worker_id=w_dead, expected_generation=1)

    s_live_act = repo.assign_session_to_worker(session_id=f"sid-la-{suffix}", tenant_id=tenant, agent_id=agent_id, worker_id=w_live)
    repo.activate_agent_session(session_id=s_live_act["session_id"], tenant_id=tenant, agent_id=agent_id, worker_id=w_live, expected_generation=1)

    _expire_worker_lease_in_db(migration_url, w_dead, seconds_ago=60.0)
    res = repo.reconcile_stale_workers_and_sessions(worker_grace_sec=5.0)
    assert w_dead in res["reconciled_workers"]
    assert w_live not in res["reconciled_workers"]
    assert s_dead_res["session_id"] in res["reconciled_sessions"]
    assert s_dead_act["session_id"] in res["reconciled_sessions"]
    assert s_live_act["session_id"] not in res["reconciled_sessions"]

    rec_dr = repo.get_agent_session_ownership(session_id=s_dead_res["session_id"], tenant_id=tenant)
    rec_da = repo.get_agent_session_ownership(session_id=s_dead_act["session_id"], tenant_id=tenant)
    rec_la = repo.get_agent_session_ownership(session_id=s_live_act["session_id"], tenant_id=tenant)
    assert rec_dr["lifecycle_state"] == "RECLAIMED" and rec_dr["fencing_generation"] == 2
    assert rec_da["lifecycle_state"] == "FAILED" and rec_da["fencing_generation"] == 2
    assert rec_la["lifecycle_state"] == "ACTIVE" and rec_la["fencing_generation"] == 1


@pytest.mark.integration
def test_11_control_plane_runtime_worker_endpoints(migration_url, runtime_url):
    apply_schema_migrations(migration_url)
    auth = PrincipalAuthenticator()
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=auth)
    mm = ModelManager(execution_mode=ExecutionMode.MOCK_ALLOWED, register_default_openrouter=False)
    mm.register_model(
        ModelMetadata(
            model_id="openai/gpt-4o-mini",
            provider=ProviderType.OPENROUTER,
            display_name="GPT-4o Mini",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=128000,
            max_output_tokens=4096,
            pricing=ModelPricing(0.15, 0.075, 0.60),
            supports_tools=True,
            is_voice_certified=True,
        )
    )
    app = create_control_plane_app(
        deps=ControlPlaneDependencies(strict_mode=True, authenticator=auth, model_repo=repo, model_manager=mm),
        enable_dev_simulation=False,
    )
    client = TestClient(app)

    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-rtapi-{suffix}"
    hdr = {"Authorization": f"Bearer {mint_test_principal_token('ops', tenant, ['agent:read', 'agent:write'])}"}

    agent_id = f"agent-{suffix}"
    wid = f"worker-api-{suffix}"
    repo.upsert_agent(tenant, {"agent_id": agent_id, "name": "A", "model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True})
    repo.register_worker(worker_id=wid, tenant_id=tenant, runtime_instance_id="inst-api", max_capacity=3)

    assigned = client.post(
        "/api/v1/runtime/workers/assign",
        headers=hdr,
        json={"session_id": f"sid-api-{suffix}", "agent_id": agent_id},
    )
    assert assigned.status_code == 200
    assert assigned.json()["assignment"]["worker_id"] == wid

    listing = client.get("/api/v1/runtime/workers", headers=hdr)
    assert listing.status_code == 200
    data = listing.json()
    assert data["active_sessions"] == 1
    assert data["state_counts"]["HEALTHY"] == 1

    drained = client.post(f"/api/v1/runtime/workers/{wid}/drain", headers=hdr, json={})
    assert drained.status_code == 200
    assert drained.json()["worker"]["lifecycle_state"] == "DRAINING"
