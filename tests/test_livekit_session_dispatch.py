"""
Production LiveKit Session Dispatch & Termination Tests.
Uses mocked LiveKitAPI clients (no live LiveKit calls) and real PostgreSQL 16 persistence.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import uuid
from types import SimpleNamespace
import pytest
from fastapi.testclient import TestClient

from conftest import mint_test_principal_token
from src.core.auth import PrincipalAuthenticator
from src.core.config_schema import ConfigurationError
from src.core.livekit_dispatch import (
    LiveKitDispatchError,
    LiveKitSessionDispatcher,
    LiveKitSessionTerminator,
)
from src.core.livekit_worker import WorkerCoordinator
from src.core.model_manager import (
    ExecutionMode,
    ModelLifecycle,
    ModelManager,
    ModelMetadata,
    ModelPricing,
    ProviderType,
)
from src.core.model_persistence import PostgresModelRepository
from src.core.schema_migrations import apply_schema_migrations
from src.web.server import ControlPlaneDependencies, create_control_plane_app


class _FakeRoomSvc:
    def __init__(self, *, fail_create: bool = False, slow_create: bool = False, fail_delete: bool = False):
        self.fail_create = fail_create
        self.slow_create = slow_create
        self.fail_delete = fail_delete
        self.created_rooms = []
        self.deleted_rooms = []

    async def create_room(self, req):
        if self.slow_create:
            await asyncio.sleep(1.0)
        if self.fail_create:
            raise RuntimeError("LiveKit Twirp 500")
        self.created_rooms.append(req)
        return SimpleNamespace(name=req.name, metadata=req.metadata)

    async def delete_room(self, req):
        if self.fail_delete:
            raise RuntimeError("LiveKit delete_room 503")
        self.deleted_rooms.append(req.room)
        return SimpleNamespace()


class _FakeDispatchSvc:
    def __init__(self, *, existing=None, fail_create: bool = False):
        self.dispatches = list(existing or [])
        self.fail_create = fail_create
        self.created = []
        self.deleted = []

    async def list_dispatch(self, room_name: str):
        return [d for d in self.dispatches if getattr(d, "room", room_name) == room_name]

    async def create_dispatch(self, req):
        if self.fail_create:
            raise RuntimeError("Dispatch failed")
        d = SimpleNamespace(
            id=f"disp-{len(self.dispatches) + 1}",
            agent_name=req.agent_name,
            room=req.room,
            metadata=req.metadata,
        )
        self.dispatches.append(d)
        self.created.append(req)
        return d

    async def delete_dispatch(self, dispatch_id: str, room_name: str):
        self.deleted.append((dispatch_id, room_name))
        self.dispatches = [d for d in self.dispatches if d.id != dispatch_id]
        return SimpleNamespace(id=dispatch_id)


class _FakeLiveKitAPI:
    def __init__(self, room_svc: _FakeRoomSvc, dispatch_svc: _FakeDispatchSvc):
        self.room = room_svc
        self.agent_dispatch = dispatch_svc

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _make_mm() -> ModelManager:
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
    return mm


def test_04_missing_livekit_config_fails_closed():
    with pytest.raises(ConfigurationError):
        LiveKitSessionDispatcher(livekit_url="", api_key="k", api_secret="s", model_repo=object())
    with pytest.raises(ConfigurationError):
        LiveKitSessionTerminator(livekit_url="wss://lk.example.com", api_key="", api_secret="s", model_repo=object())


@pytest.mark.integration
def test_01_02_03_10_11_13_14_dispatch_termination_idempotency_and_no_secret_leak(migration_url, runtime_url):
    apply_schema_migrations(migration_url)
    auth = PrincipalAuthenticator()
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=auth)
    mm = _make_mm()

    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-lkd-{suffix}"
    agent_id = f"agent-lkd-{suffix}"
    wid = f"worker-lkd-{suffix}"
    repo.upsert_agent(
        tenant,
        {"agent_id": agent_id, "name": "LK", "model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True},
    )
    repo.register_worker(worker_id=wid, tenant_id=tenant, runtime_instance_id="inst-1", max_capacity=2)

    # 3. Missing dispatcher in production mode fails closed (503) before reserving capacity
    app_missing = create_control_plane_app(
        deps=ControlPlaneDependencies(
            strict_mode=True,
            authenticator=auth,
            model_repo=repo,
            model_manager=mm,
            require_livekit_dispatch=True,
        ),
        enable_dev_simulation=False,
    )
    c_missing = TestClient(app_missing)
    hdr = {"Authorization": f"Bearer {mint_test_principal_token('user-1', tenant, ['agent:read', 'agent:write'])}"}
    assert c_missing.post("/api/v1/sessions", headers=hdr, json={"agent_id": agent_id}).status_code == 503
    assert repo.list_workers(tenant)[0]["active_sessions"] == 0

    # 1, 2, 10, 11, 13, 14: Production dispatcher + terminator
    room_svc = _FakeRoomSvc()
    disp_svc = _FakeDispatchSvc()
    lk_secret = "super-secret-livekit-api-secret-xyz"
    lk_key = "super-secret-livekit-api-key-abc"

    dispatcher = LiveKitSessionDispatcher(
        livekit_url="wss://lk.example.com",
        api_key=lk_key,
        api_secret=lk_secret,
        model_repo=repo,
        api_client_factory=lambda _u, _k, _s: _FakeLiveKitAPI(room_svc, disp_svc),
    )
    terminator = LiveKitSessionTerminator(
        livekit_url="wss://lk.example.com",
        api_key=lk_key,
        api_secret=lk_secret,
        model_repo=repo,
        api_client_factory=lambda _u, _k, _s: _FakeLiveKitAPI(room_svc, disp_svc),
    )

    app = create_control_plane_app(
        deps=ControlPlaneDependencies(
            strict_mode=True,
            authenticator=auth,
            model_repo=repo,
            model_manager=mm,
            session_dispatcher=dispatcher,
            session_terminator=terminator,
            require_livekit_dispatch=True,
        ),
        enable_dev_simulation=False,
    )
    client = TestClient(app)

    start_resp = client.post("/api/v1/sessions", headers=hdr, json={"agent_id": agent_id})
    assert start_resp.status_code == 200
    s_data = start_resp.json()["session"]
    sid = s_data["session_id"]
    assert len(room_svc.created_rooms) == 1
    assert len(disp_svc.created) == 1

    # Trusted metadata check
    meta = json.loads(disp_svc.created[0].metadata)
    assert meta == {
        "tenant_id": tenant,
        "agent_id": agent_id,
        "session_id": sid,
        "worker_id": wid,
        "fencing_generation": 1,
    }
    assert lk_key not in start_resp.text and lk_secret not in start_resp.text

    # 7. Duplicate dispatch returns deduplicated=True without creating second dispatch
    dup = dispatcher(
        {
            "session_id": sid,
            "tenant_id": tenant,
            "agent_id": agent_id,
            "worker_id": wid,
            "livekit_room": s_data["livekit_room"],
            "fencing_generation": 1,
        }
    )
    assert dup["deduplicated"] is True
    assert len(disp_svc.created) == 1

    # 10 & 11 & 13: Terminate and duplicate terminate -> capacity released exactly once, no secret leakage
    end1 = client.post(f"/api/v1/sessions/{sid}/end", headers=hdr, json={"reason": "DONE"})
    assert end1.status_code == 200
    assert repo.list_workers(tenant)[0]["active_sessions"] == 0
    assert len(room_svc.deleted_rooms) == 1

    end2 = client.post(f"/api/v1/sessions/{sid}/end", headers=hdr, json={"reason": "DUP"})
    assert end2.status_code == 200
    assert repo.list_workers(tenant)[0]["active_sessions"] == 0

    hist = client.get(f"/api/v1/sessions/{sid}/history", headers=hdr)
    assert lk_key not in hist.text and lk_secret not in hist.text


@pytest.mark.integration
@pytest.mark.asyncio
async def test_05_06_08_09_12_timeout_room_failure_mismatches_and_partial_cleanup(migration_url, runtime_url):
    apply_schema_migrations(migration_url)
    auth = PrincipalAuthenticator()
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=auth)
    mm = _make_mm()

    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-lkf-{suffix}"
    agent_id = f"agent-lkf-{suffix}"
    wid = f"worker-lkf-{suffix}"
    repo.upsert_agent(
        tenant,
        {"agent_id": agent_id, "name": "LKF", "model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True},
    )
    repo.register_worker(worker_id=wid, tenant_id=tenant, runtime_instance_id="inst-1", max_capacity=3)

    # 5. Dispatch timeout rolls back capacity & marks session FAILED
    disp_timeout = LiveKitSessionDispatcher(
        livekit_url="wss://lk.example.com",
        api_key="k",
        api_secret="s",
        model_repo=repo,
        timeout_sec=0.05,
        api_client_factory=lambda _u, _k, _s: _FakeLiveKitAPI(_FakeRoomSvc(slow_create=True), _FakeDispatchSvc()),
    )
    app_to = create_control_plane_app(
        deps=ControlPlaneDependencies(
            strict_mode=True,
            authenticator=auth,
            model_repo=repo,
            model_manager=mm,
            session_dispatcher=disp_timeout,
            require_livekit_dispatch=True,
        ),
        enable_dev_simulation=False,
    )
    c_to = TestClient(app_to)
    hdr = {"Authorization": f"Bearer {mint_test_principal_token('user-1', tenant, ['agent:read', 'agent:write'])}"}
    sid_to = f"sid-to-{suffix}"
    assert c_to.post("/api/v1/sessions", headers=hdr, json={"agent_id": agent_id, "session_id": sid_to}).status_code == 503
    assert repo.list_workers(tenant)[0]["active_sessions"] == 0
    assert repo.get_agent_session_ownership(session_id=sid_to, tenant_id=tenant)["lifecycle_state"] == "FAILED"

    # 6. Room creation failure rolls back capacity
    disp_fail = LiveKitSessionDispatcher(
        livekit_url="wss://lk.example.com",
        api_key="k",
        api_secret="s",
        model_repo=repo,
        api_client_factory=lambda _u, _k, _s: _FakeLiveKitAPI(_FakeRoomSvc(fail_create=True), _FakeDispatchSvc()),
    )
    app_fail = create_control_plane_app(
        deps=ControlPlaneDependencies(
            strict_mode=True,
            authenticator=auth,
            model_repo=repo,
            model_manager=mm,
            session_dispatcher=disp_fail,
            require_livekit_dispatch=True,
        ),
        enable_dev_simulation=False,
    )
    sid_rf = f"sid-rf-{suffix}"
    assert TestClient(app_fail).post("/api/v1/sessions", headers=hdr, json={"agent_id": agent_id, "session_id": sid_rf}).status_code == 503
    assert repo.list_workers(tenant)[0]["active_sessions"] == 0

    # 8 & 9. Worker mismatch & tenant/agent mismatch fail closed
    sid_ok = f"sid-mm-{suffix}"
    repo.assign_session_to_worker(session_id=sid_ok, tenant_id=tenant, agent_id=agent_id, worker_id=wid)
    disp_ok = LiveKitSessionDispatcher(
        livekit_url="wss://lk.example.com",
        api_key="k",
        api_secret="s",
        model_repo=repo,
        api_client_factory=lambda _u, _k, _s: _FakeLiveKitAPI(_FakeRoomSvc(), _FakeDispatchSvc()),
    )
    with pytest.raises(LiveKitDispatchError, match="worker mismatch"):
        await disp_ok.dispatch(
            {"session_id": sid_ok, "tenant_id": tenant, "agent_id": agent_id, "worker_id": "other-worker", "livekit_room": "r"}
        )
    with pytest.raises(LiveKitDispatchError, match="agent mismatch"):
        await disp_ok.dispatch(
            {"session_id": sid_ok, "tenant_id": tenant, "agent_id": "other-agent", "worker_id": wid, "livekit_room": "r"}
        )
    with pytest.raises(LiveKitDispatchError, match="no ownership reservation"):
        await disp_ok.dispatch(
            {"session_id": sid_ok, "tenant_id": f"other-tenant-{suffix}", "agent_id": agent_id, "worker_id": wid, "livekit_room": "r"}
        )

    # 12. Partial failure during room cleanup preserves durable TERMINATED state & capacity=0
    term_partial = LiveKitSessionTerminator(
        livekit_url="wss://lk.example.com",
        api_key="k",
        api_secret="s",
        model_repo=repo,
        api_client_factory=lambda _u, _k, _s: _FakeLiveKitAPI(_FakeRoomSvc(fail_delete=True), _FakeDispatchSvc()),
    )
    t_res = await term_partial.terminate(tenant, sid_ok, reason="PARTIAL_TEST")
    assert t_res["status"] == "terminated"
    assert "room_delete:RuntimeError" in (t_res["room_cleanup_error"] or "")
    assert repo.get_agent_session_ownership(session_id=sid_ok, tenant_id=tenant)["lifecycle_state"] == "TERMINATED"
    assert repo.list_workers(tenant)[0]["active_sessions"] == 0
