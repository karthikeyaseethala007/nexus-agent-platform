"""
LiveKit Dispatch Concurrency & Lifecycle Race Hardening Tests.
Uses deterministic async coordination, mocked LiveKitAPI clients, and real PostgreSQL 16.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import uuid
from types import SimpleNamespace
import pytest

from src.core.auth import PrincipalAuthenticator
from src.core.livekit_dispatch import (
    LiveKitDispatchError,
    LiveKitSessionDispatcher,
    LiveKitSessionTerminator,
)
from src.core.model_persistence import PostgresModelRepository, SessionOwnershipError
from src.core.schema_migrations import apply_schema_migrations


class _ConcRoomSvc:
    def __init__(self, *, entered: asyncio.Event | None = None, release: asyncio.Event | None = None, timeout_once: bool = False):
        self.entered = entered
        self.release = release
        self.timeout_once = timeout_once
        self.create_calls = 0
        self.deleted_rooms = []

    async def create_room(self, req):
        self.create_calls += 1
        if self.timeout_once and self.create_calls == 1:
            await asyncio.sleep(0.5)
        if self.entered is not None:
            self.entered.set()
        if self.release is not None:
            await self.release.wait()
        return SimpleNamespace(name=req.name, metadata=req.metadata)

    async def delete_room(self, req):
        self.deleted_rooms.append(req.room)
        return SimpleNamespace()


class _ConcDispatchSvc:
    def __init__(self, *, existing=None, entered: asyncio.Event | None = None, release: asyncio.Event | None = None):
        self.dispatches = list(existing or [])
        self.entered = entered
        self.release = release
        self.create_calls = 0
        self.deleted = []

    async def list_dispatch(self, room_name: str):
        return [d for d in self.dispatches if getattr(d, "room", room_name) == room_name]

    async def create_dispatch(self, req):
        self.create_calls += 1
        if self.entered is not None:
            self.entered.set()
        if self.release is not None:
            await self.release.wait()
        d = SimpleNamespace(id=f"disp-{self.create_calls}", agent_name=req.agent_name, room=req.room, metadata=req.metadata)
        self.dispatches.append(d)
        return d

    async def delete_dispatch(self, dispatch_id: str, room_name: str):
        self.deleted.append((dispatch_id, room_name))
        self.dispatches = [d for d in self.dispatches if d.id != dispatch_id]
        return SimpleNamespace(id=dispatch_id)


class _FakeLK:
    def __init__(self, r, d):
        self.room = r
        self.agent_dispatch = d

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


@pytest.mark.integration
@pytest.mark.asyncio
async def test_concurrent_duplicate_dispatch_and_retry_after_success_and_timeout(migration_url, runtime_url):
    apply_schema_migrations(migration_url)
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=PrincipalAuthenticator())
    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-dc-{suffix}"
    agent_id = f"agent-dc-{suffix}"
    wid = f"worker-dc-{suffix}"

    repo.upsert_agent(tenant, {"agent_id": agent_id, "name": "DC", "model_id": "m", "credential_mode": "TENANT", "enabled": True})
    repo.register_worker(worker_id=wid, tenant_id=tenant, runtime_instance_id="inst-1", max_capacity=5)

    # 1. Two concurrent dispatch attempts -> only 1 creates dispatch; 2nd rejected by PostgreSQL DISPATCHING lock
    sid1 = f"sid-dc1-{suffix}"
    repo.assign_session_to_worker(session_id=sid1, tenant_id=tenant, agent_id=agent_id, worker_id=wid)
    entered = asyncio.Event()
    release = asyncio.Event()
    r_svc = _ConcRoomSvc(entered=entered, release=release)
    d_svc = _ConcDispatchSvc()
    disp = LiveKitSessionDispatcher(
        livekit_url="wss://lk.example.com",
        api_key="k",
        api_secret="s",
        model_repo=repo,
        api_client_factory=lambda *_: _FakeLK(r_svc, d_svc),
    )
    payload1 = {"session_id": sid1, "tenant_id": tenant, "agent_id": agent_id, "worker_id": wid, "livekit_room": f"r-{sid1}", "fencing_generation": 1}

    t1 = asyncio.create_task(disp.dispatch(payload1))
    await entered.wait()
    with pytest.raises(LiveKitDispatchError, match="Concurrent dispatch"):
        await disp.dispatch(payload1)
    release.set()
    res1 = await t1
    assert res1["deduplicated"] is False
    assert d_svc.create_calls == 1

    # 2. Retry after successful dispatch returns deduplicated=True without calling create_dispatch again
    res1_retry = await disp.dispatch(payload1)
    assert res1_retry["deduplicated"] is True
    assert d_svc.create_calls == 1

    # 3. Retry after dispatch timeout succeeds cleanly (DISPATCHING -> FAILED -> DISPATCHING -> DISPATCHED)
    sid2 = f"sid-dc2-{suffix}"
    repo.assign_session_to_worker(session_id=sid2, tenant_id=tenant, agent_id=agent_id, worker_id=wid)
    r_to = _ConcRoomSvc(timeout_once=True)
    d_to = _ConcDispatchSvc()
    disp_to = LiveKitSessionDispatcher(
        livekit_url="wss://lk.example.com",
        api_key="k",
        api_secret="s",
        model_repo=repo,
        timeout_sec=0.05,
        api_client_factory=lambda *_: _FakeLK(r_to, d_to),
    )
    payload2 = {"session_id": sid2, "tenant_id": tenant, "agent_id": agent_id, "worker_id": wid, "livekit_room": f"r-{sid2}", "fencing_generation": 1}
    with pytest.raises(LiveKitDispatchError, match="Timed out"):
        await disp_to.dispatch(payload2)
    res2 = await disp_to.dispatch(payload2)
    assert res2["deduplicated"] is False
    assert d_to.create_calls == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_mismatched_and_stale_dispatch_metadata_rejected(migration_url, runtime_url):
    apply_schema_migrations(migration_url)
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=PrincipalAuthenticator())
    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-mm-{suffix}"
    agent_id = f"agent-mm-{suffix}"
    wid = f"worker-mm-{suffix}"

    repo.upsert_agent(tenant, {"agent_id": agent_id, "name": "MM", "model_id": "m", "credential_mode": "TENANT", "enabled": True})
    repo.register_worker(worker_id=wid, tenant_id=tenant, runtime_instance_id="inst-1", max_capacity=5)
    sid = f"sid-mm-{suffix}"
    repo.assign_session_to_worker(session_id=sid, tenant_id=tenant, agent_id=agent_id, worker_id=wid)

    # Stale generation (0 instead of 1) or wrong worker/agent/tenant must be rejected, NEVER treated as duplicate
    for bad_meta in [
        {"session_id": sid, "tenant_id": tenant, "agent_id": agent_id, "worker_id": wid, "fencing_generation": 0},
        {"session_id": sid, "tenant_id": tenant, "agent_id": agent_id, "worker_id": "other-w", "fencing_generation": 1},
        {"session_id": sid, "tenant_id": tenant, "agent_id": "other-a", "worker_id": wid, "fencing_generation": 1},
        {"session_id": sid, "tenant_id": "other-t", "agent_id": agent_id, "worker_id": wid, "fencing_generation": 1},
    ]:
        stale_disp = SimpleNamespace(id="disp-stale", room=f"r-{sid}", metadata=json.dumps(bad_meta))
        disp = LiveKitSessionDispatcher(
            livekit_url="wss://lk.example.com",
            api_key="k",
            api_secret="s",
            model_repo=repo,
            api_client_factory=lambda *_, sd=stale_disp: _FakeLK(_ConcRoomSvc(), _ConcDispatchSvc(existing=[sd])),
        )
        with pytest.raises(LiveKitDispatchError, match="Mismatched or stale dispatch metadata"):
            await disp.dispatch({"session_id": sid, "tenant_id": tenant, "agent_id": agent_id, "worker_id": wid, "livekit_room": f"r-{sid}", "fencing_generation": 1})


@pytest.mark.integration
@pytest.mark.asyncio
async def test_termination_racing_with_inflight_dispatch_and_concurrent_cleanup(migration_url, runtime_url):
    apply_schema_migrations(migration_url)
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=PrincipalAuthenticator())
    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-race-{suffix}"
    agent_id = f"agent-race-{suffix}"
    wid = f"worker-race-{suffix}"

    repo.upsert_agent(tenant, {"agent_id": agent_id, "name": "R", "model_id": "m", "credential_mode": "TENANT", "enabled": True})
    repo.register_worker(worker_id=wid, tenant_id=tenant, runtime_instance_id="inst-1", max_capacity=2)
    sid = f"sid-race-{suffix}"
    repo.assign_session_to_worker(session_id=sid, tenant_id=tenant, agent_id=agent_id, worker_id=wid)

    entered = asyncio.Event()
    release = asyncio.Event()
    r_svc = _ConcRoomSvc()
    d_svc = _ConcDispatchSvc(entered=entered, release=release)
    disp = LiveKitSessionDispatcher(
        livekit_url="wss://lk.example.com",
        api_key="k",
        api_secret="s",
        model_repo=repo,
        api_client_factory=lambda *_: _FakeLK(r_svc, d_svc),
    )
    term = LiveKitSessionTerminator(
        livekit_url="wss://lk.example.com",
        api_key="k",
        api_secret="s",
        model_repo=repo,
        api_client_factory=lambda *_: _FakeLK(r_svc, d_svc),
    )

    # Start dispatch, pause during create_dispatch, then terminate concurrently!
    d_task = asyncio.create_task(
        disp.dispatch({"session_id": sid, "tenant_id": tenant, "agent_id": agent_id, "worker_id": wid, "livekit_room": f"tenant-{tenant}__{sid}", "fencing_generation": 1})
    )
    await entered.wait()

    # Concurrent duplicate terminations while dispatch is in-flight
    t_res1, t_res2 = await asyncio.gather(
        term.terminate(tenant, sid, reason="USER_CANCEL"),
        term.terminate(tenant, sid, reason="DUP_CANCEL"),
    )
    assert t_res1["status"] == "terminated"
    assert t_res2["status"] == "terminated"
    assert repo.list_workers(tenant)[0]["active_sessions"] == 0

    # Release in-flight dispatch -> must detect TERMINATED state, clean up room/dispatch, and fail closed!
    release.set()
    with pytest.raises(LiveKitDispatchError, match="terminated or fenced"):
        await d_task

    # Ended session cannot become ACTIVE again and capacity remains 0
    with pytest.raises(SessionOwnershipError):
        repo.activate_agent_session(session_id=sid, tenant_id=tenant, agent_id=agent_id, worker_id=wid, expected_generation=1)
    assert repo.list_workers(tenant)[0]["active_sessions"] == 0
    assert len(r_svc.deleted_rooms) >= 1
