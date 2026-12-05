"""
Distributed LiveKit Cleanup Recovery Tests.
Verifies cross-replica PostgreSQL cleanup locking, lease expiration, MaintenanceRunner
reconciliation, bounded retries, RLS isolation, and idempotent capacity release
against real PostgreSQL 16 and mocked LiveKitAPI clients.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
import uuid
from types import SimpleNamespace
import pytest

from src.core.auth import PrincipalAuthenticator
from src.core.livekit_dispatch import LiveKitSessionTerminator
from src.core.maintenance_runner import MaintenanceRunner, MaintenanceRunnerConfig
from src.core.model_persistence import (
    PostgresMaintenanceCleanupRepository,
    PostgresModelRepository,
    SessionOwnershipError,
)
from src.core.schema_migrations import apply_schema_migrations


class _MockRoomSvc:
    def __init__(
        self,
        *,
        entered: asyncio.Event | None = None,
        release: asyncio.Event | None = None,
        fail_errors: list[Exception] | None = None,
    ):
        self.entered = entered
        self.release = release
        self.fail_errors = list(fail_errors or [])
        self.deleted_rooms: list[str] = []
        self.delete_calls = 0

    async def delete_room(self, req):
        self.delete_calls += 1
        if self.entered is not None:
            self.entered.set()
        if self.release is not None:
            await self.release.wait()
        if self.fail_errors:
            err = self.fail_errors.pop(0)
            if err is not None:
                raise err
        self.deleted_rooms.append(req.room)
        return SimpleNamespace()


class _MockDispatchSvc:
    def __init__(self, *, dispatches=None, fail_delete_errors: dict[str, Exception] | None = None):
        self.dispatches = list(dispatches or [])
        self.fail_delete_errors = dict(fail_delete_errors or {})
        self.deleted: list[tuple[str, str]] = []
        self.list_calls = 0

    async def list_dispatch(self, room_name: str):
        self.list_calls += 1
        return [d for d in self.dispatches if getattr(d, "room", room_name) == room_name]

    async def delete_dispatch(self, dispatch_id: str, room_name: str):
        if dispatch_id in self.fail_delete_errors:
            err = self.fail_delete_errors.pop(dispatch_id)
            raise err
        self.deleted.append((dispatch_id, room_name))
        self.dispatches = [d for d in self.dispatches if d.id != dispatch_id]
        return SimpleNamespace(id=dispatch_id)


class _FakeLK:
    def __init__(self, room_svc: _MockRoomSvc, dispatch_svc: _MockDispatchSvc):
        self.room = room_svc
        self.agent_dispatch = dispatch_svc

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def _setup_dispatched_session(
    repo: PostgresModelRepository,
    *,
    tenant_id: str,
    agent_id: str,
    worker_id: str,
    session_id: str,
    dispatch_id: str = "disp-1",
    room_prefix: str = "tenant-",
):
    repo.upsert_agent(
        tenant_id,
        {
            "agent_id": agent_id,
            "name": f"Agent-{agent_id}",
            "model_id": "m",
            "credential_mode": "TENANT",
            "enabled": True,
        },
    )
    repo.register_worker(
        worker_id=worker_id,
        tenant_id=tenant_id,
        runtime_instance_id=f"inst-{worker_id}",
        max_capacity=5,
    )
    res = repo.assign_session_to_worker(
        session_id=session_id,
        tenant_id=tenant_id,
        agent_id=agent_id,
        worker_id=worker_id,
    )
    fencing_gen = int(res["fencing_generation"])
    repo.begin_session_dispatch(
        tenant_id=tenant_id,
        session_id=session_id,
        agent_id=agent_id,
        worker_id=worker_id,
        expected_generation=fencing_gen,
    )
    livekit_room = f"{room_prefix}{tenant_id}__{session_id}"
    repo.complete_session_dispatch(
        tenant_id=tenant_id,
        session_id=session_id,
        worker_id=worker_id,
        expected_generation=fencing_gen,
        dispatch_id=dispatch_id,
    )
    return fencing_gen, livekit_room


@pytest.mark.integration
@pytest.mark.asyncio
async def test_01_05_09_concurrent_replicas_repeated_terminate_and_single_capacity_release(migration_url, runtime_url):
    """
    1. Two independent control-plane replicas attempt cleanup simultaneously -> only one claims & runs LiveKit cleanup.
    5. Repeated termination requests after completion are idempotent.
    9. Worker active_sessions is decremented exactly once.
    """
    apply_schema_migrations(migration_url)
    repo_a = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=PrincipalAuthenticator())
    repo_b = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=PrincipalAuthenticator())
    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-cl-{suffix}"
    agent_id = f"agent-cl-{suffix}"
    wid = f"worker-cl-{suffix}"
    sid = f"sess-cl-{suffix}"

    fencing_gen, room_name = _setup_dispatched_session(
        repo_a, tenant_id=tenant, agent_id=agent_id, worker_id=wid, session_id=sid, dispatch_id="disp-1"
    )
    entered = asyncio.Event()
    release = asyncio.Event()
    room_svc = _MockRoomSvc(entered=entered, release=release)
    disp_svc = _MockDispatchSvc(
        dispatches=[
            SimpleNamespace(
                id="disp-1",
                room=room_name,
                metadata=json.dumps({"tenant_id": tenant, "session_id": sid, "fencing_generation": fencing_gen}),
            )
        ]
    )

    term_a = LiveKitSessionTerminator(
        livekit_url="https://lk.example",
        api_key="k",
        api_secret="s",
        model_repo=repo_a,
        cleanup_owner="replica-a",
        timeout_sec=5.0,
        api_client_factory=lambda *_: _FakeLK(room_svc, disp_svc),
    )
    term_b = LiveKitSessionTerminator(
        livekit_url="https://lk.example",
        api_key="k",
        api_secret="s",
        model_repo=repo_b,
        cleanup_owner="replica-b",
        timeout_sec=5.0,
        api_client_factory=lambda *_: _FakeLK(room_svc, disp_svc),
    )

    task_a = asyncio.create_task(term_a.terminate(tenant, sid, reason="USER_ENDED"))
    await asyncio.wait_for(entered.wait(), timeout=3.0)

    # Replica B races while Replica A holds the durable PostgreSQL cleanup lease.
    res_b = await term_b.terminate(tenant, sid, reason="USER_ENDED")
    assert res_b["status"] == "cleanup_in_progress"
    assert res_b["cleanup_state"] == "IN_PROGRESS"

    release.set()
    res_a = await task_a
    assert res_a["status"] == "terminated"
    assert res_a["room_cleanup_error"] is None
    assert room_svc.delete_calls == 1
    assert disp_svc.deleted == [("disp-1", room_name)]

    # Repeated termination request is a clean idempotent no-op without extra LiveKit calls.
    res_repeat = await term_b.terminate(tenant, sid, reason="USER_ENDED")
    assert res_repeat["status"] == "terminated"
    assert res_repeat["cleanup_state"] == "COMPLETED"
    assert room_svc.delete_calls == 1

    # Worker capacity released exactly once (0 active sessions, never negative).
    w = next(x for x in repo_a.list_workers(tenant_id=tenant) if x["worker_id"] == wid)
    assert w["active_sessions"] == 0
    own = repo_a.get_agent_session_ownership(session_id=sid, tenant_id=tenant)
    assert own["lifecycle_state"] == "TERMINATED"
    assert own["cleanup_state"] == "COMPLETED"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_02_03_07_crash_lease_expiry_stale_owner_and_maintenance_runner_recovery(
    migration_url, runtime_url, maintenance_url
):
    """
    2. Process crash after acquiring cleanup ownership leaves IN_PROGRESS with lease.
    7. Stale cleanup owner attempting complete_livekit_cleanup after lease expiry is rejected.
    3. MaintenanceRunner (nexus_maintenance) discovers and recovers expired cleanup lease.
    """
    if not maintenance_url:
        pytest.skip("maintenance_url fixture not configured")

    apply_schema_migrations(migration_url)
    app_repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=PrincipalAuthenticator())
    maint_repo = PostgresMaintenanceCleanupRepository(maintenance_url)
    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-rec-{suffix}"
    agent_id = f"agent-rec-{suffix}"
    wid = f"worker-rec-{suffix}"
    sid = f"sess-rec-{suffix}"

    fencing_gen, room_name = _setup_dispatched_session(
        app_repo, tenant_id=tenant, agent_id=agent_id, worker_id=wid, session_id=sid, dispatch_id="disp-crash"
    )
    app_repo.release_worker_session(session_id=sid, tenant_id=tenant, agent_id=agent_id, worker_id=wid, reason="CRASH_TEST")
    app_repo.schedule_livekit_cleanup(tenant_id=tenant, session_id=sid, cleanup_room=room_name, dispatch_id="disp-crash")

    # Simulate crashed replica-dead acquiring a short 0.1s lease and never completing it.
    claim = app_repo.claim_livekit_cleanup(
        tenant_id=tenant,
        session_id=sid,
        cleanup_owner="replica-dead",
        lease_ttl_sec=0.1,
        max_attempts=5,
    )
    assert claim["claimed"] is True
    await asyncio.sleep(0.15)

    # MaintenanceRunner runs with nexus_maintenance and recovers the expired cleanup.
    room_svc = _MockRoomSvc()
    disp_svc = _MockDispatchSvc(
        dispatches=[
            SimpleNamespace(
                id="disp-crash",
                room=room_name,
                metadata=json.dumps({"tenant_id": tenant, "session_id": sid, "fencing_generation": fencing_gen}),
            )
        ]
    )
    maint_terminator = LiveKitSessionTerminator(
        livekit_url="https://lk.example",
        api_key="k",
        api_secret="s",
        model_repo=maint_repo,
        cleanup_owner="maint-runner-1",
        timeout_sec=5.0,
        api_client_factory=lambda *_: _FakeLK(room_svc, disp_svc),
    )

    runner = MaintenanceRunner(
        MaintenanceRunnerConfig(
            maintenance_mode_enabled=True,
            grace_period_sec=60.0,
            batch_size=50,
        ),
        maintenance_db_url=maintenance_url,
        cleanup_reconciler=lambda cfg: asyncio.run(
            maint_terminator.recover_abandoned_cleanups(tenant_id=None, batch_size=cfg.batch_size)
        ),
    )
    sweep_res = await runner.run_once()
    assert sweep_res["cleanup_recovery"]["recovered_count"] >= 1
    assert room_name in room_svc.deleted_rooms
    assert disp_svc.deleted == [("disp-crash", room_name)]

    # Stale crashed owner waking up late cannot overwrite COMPLETED or another owner's lease.
    with pytest.raises(SessionOwnershipError):
        app_repo.complete_livekit_cleanup(
            tenant_id=tenant,
            session_id=sid,
            cleanup_owner="replica-dead",
            success=False,
            error="late_stale_write",
        )

    own = app_repo.get_agent_session_ownership(session_id=sid, tenant_id=tenant)
    assert own["lifecycle_state"] == "TERMINATED"
    assert own["cleanup_state"] == "COMPLETED"
    assert next(x for x in app_repo.list_workers(tenant_id=tenant) if x["worker_id"] == wid)["active_sessions"] == 0


@pytest.mark.integration
@pytest.mark.asyncio
async def test_04_06_10_transient_retry_not_found_idempotency_partial_dispatch_filter_and_permanent_failure(
    migration_url, runtime_url
):
    """
    4. Transient failure -> FAILED_RETRYABLE -> successful retry (including remote-timeout 'not found' idempotency).
    6. Partial dispatch & room cleanup: skips unmatched/stale-generation dispatches.
    10. Permanent failure after retry exhaustion (max_attempts).
    """
    apply_schema_migrations(migration_url)
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=PrincipalAuthenticator())
    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-ret-{suffix}"
    agent_id = f"agent-ret-{suffix}"
    wid = f"worker-ret-{suffix}"
    sid1 = f"sess-ret1-{suffix}"
    sid2 = f"sess-perm-{suffix}"

    fg1, room1 = _setup_dispatched_session(
        repo, tenant_id=tenant, agent_id=agent_id, worker_id=wid, session_id=sid1, dispatch_id="disp-match"
    )
    # First attempt fails on delete_room (transient); foreign & stale dispatches must NOT be deleted.
    room_svc1 = _MockRoomSvc(fail_errors=[RuntimeError("transient_503"), RuntimeError("room not found")])
    disp_svc1 = _MockDispatchSvc(
        dispatches=[
            SimpleNamespace(
                id="disp-match",
                room=room1,
                metadata=json.dumps({"tenant_id": tenant, "session_id": sid1, "fencing_generation": fg1}),
            ),
            SimpleNamespace(
                id="disp-stale",
                room=room1,
                metadata=json.dumps({"tenant_id": tenant, "session_id": sid1, "fencing_generation": fg1 - 1}),
            ),
            SimpleNamespace(
                id="disp-other-tenant",
                room=room1,
                metadata=json.dumps({"tenant_id": "other-tenant", "session_id": sid1, "fencing_generation": fg1}),
            ),
        ]
    )
    term1 = LiveKitSessionTerminator(
        livekit_url="https://lk.example",
        api_key="k",
        api_secret="s",
        model_repo=repo,
        cleanup_owner="ctrl-retry",
        backoff_sec=0.05,
        max_attempts=3,
        api_client_factory=lambda *_: _FakeLK(room_svc1, disp_svc1),
    )

    res1 = await term1.terminate(tenant, sid1)
    assert res1["room_cleanup_error"] == "room_delete:RuntimeError"
    assert disp_svc1.deleted == [("disp-match", room1)]
    # Foreign and stale dispatches were left untouched!
    assert {d.id for d in disp_svc1.dispatches} == {"disp-stale", "disp-other-tenant"}

    own1 = repo.get_agent_session_ownership(session_id=sid1, tenant_id=tenant)
    assert own1["cleanup_state"] == "FAILED_RETRYABLE"
    assert own1["cleanup_attempts"] == 1

    # Wait for tiny backoff, then retry -> room returns "not found" (already gone remotely) -> COMPLETED!
    await asyncio.sleep(0.08)
    rec1 = await term1.recover_abandoned_cleanups(tenant_id=tenant, batch_size=20)
    assert rec1["recovered_count"] == 1
    own1_after = repo.get_agent_session_ownership(session_id=sid1, tenant_id=tenant)
    assert own1_after["cleanup_state"] == "COMPLETED"
    assert own1_after["lifecycle_state"] == "TERMINATED"

    # Session 2 exhausts max_attempts=2 -> PERMANENT_FAILURE
    _, _ = _setup_dispatched_session(
        repo, tenant_id=tenant, agent_id=agent_id, worker_id=wid, session_id=sid2, dispatch_id="disp-perm"
    )
    room_svc2 = _MockRoomSvc(fail_errors=[RuntimeError("err1"), RuntimeError("err2")])
    disp_svc2 = _MockDispatchSvc()
    term2 = LiveKitSessionTerminator(
        livekit_url="https://lk.example",
        api_key="k",
        api_secret="s",
        model_repo=repo,
        cleanup_owner="ctrl-perm",
        backoff_sec=0.01,
        max_attempts=2,
        api_client_factory=lambda *_: _FakeLK(room_svc2, disp_svc2),
    )
    await term2.terminate(tenant, sid2)
    await asyncio.sleep(0.03)
    rec2 = await term2.recover_abandoned_cleanups(tenant_id=tenant, batch_size=20)
    assert rec2["failed_count"] == 1
    own2 = repo.get_agent_session_ownership(session_id=sid2, tenant_id=tenant)
    assert own2["cleanup_state"] == "PERMANENT_FAILURE"
    assert own2["cleanup_attempts"] == 2
    assert next(x for x in repo.list_workers(tenant_id=tenant) if x["worker_id"] == wid)["active_sessions"] == 0


@pytest.mark.integration
def test_08_no_cross_tenant_cleanup_under_rls(migration_url, runtime_url):
    """8. Tenant B cannot inspect, claim, complete, or recover Tenant A's cleanup."""
    apply_schema_migrations(migration_url)
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=PrincipalAuthenticator())
    suffix = uuid.uuid4().hex[:8]
    tenant_a = f"tenant-a-{suffix}"
    tenant_b = f"tenant-b-{suffix}"
    agent_a = f"agent-a-{suffix}"
    wid_a = f"worker-a-{suffix}"
    sid_a = f"sess-a-{suffix}"

    _, room_a = _setup_dispatched_session(
        repo, tenant_id=tenant_a, agent_id=agent_a, worker_id=wid_a, session_id=sid_a, dispatch_id="disp-a"
    )
    repo.release_worker_session(session_id=sid_a, tenant_id=tenant_a, agent_id=agent_a, worker_id=wid_a, reason="END")
    repo.schedule_livekit_cleanup(tenant_id=tenant_a, session_id=sid_a, cleanup_room=room_a, dispatch_id="disp-a")

    assert repo.list_abandoned_livekit_cleanups(tenant_id=tenant_b, batch_size=50) == []
    cross_claim = repo.claim_livekit_cleanup(
        tenant_id=tenant_b, session_id=sid_a, cleanup_owner="attacker-b"
    )
    assert cross_claim["claimed"] is False
    assert cross_claim["reason"] == "NOT_FOUND"

    with pytest.raises(SessionOwnershipError):
        repo.complete_livekit_cleanup(
            tenant_id=tenant_b, session_id=sid_a, cleanup_owner="attacker-b", success=True
        )
