"""
Focused Tests for Voice Runtime Integration Audit Gaps:
1. POST /api/v1/sessions -> session_dispatcher -> nexus_voice_entrypoint -> LiveKitVoiceAgent (ACTIVE) -> /end (capacity released once)
2. Dispatch failure rolls back session reservation and worker capacity
3. External session termination fences active VoiceSession before turn/tool execution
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
from src.core.config_schema import CanonicalRuntimeConfig, RuntimeConstructionMode
from src.core.livekit_worker import WorkerCoordinator, WorkerRuntimeDependencies, nexus_voice_entrypoint
from src.core.model_manager import (
    ChatResponse,
    ExecutionMode,
    ModelLifecycle,
    ModelManager,
    ModelMetadata,
    ModelPricing,
    ProviderType,
    ToolCall,
)
from src.core.model_persistence import PostgresModelRepository
from src.core.schema_migrations import apply_schema_migrations
from src.core.session import VoiceSession
from src.speech.base import BaseSTT, BaseTTS
from src.web.server import ControlPlaneDependencies, create_control_plane_app


class _StubSTT(BaseSTT):
    async def initialize(self) -> None:
        pass

    async def push_audio(self, chunk: bytes) -> None:
        pass

    async def stream_results(self):
        if False:
            yield None

    async def close(self) -> None:
        pass


class _StubTTS(BaseTTS):
    async def initialize(self) -> None:
        pass

    async def synthesize_stream(self, text: str):
        if False:
            yield None

    async def interrupt(self) -> None:
        pass

    async def close(self) -> None:
        pass


class _FakeRoom:
    def __init__(self, name: str, metadata: str) -> None:
        self.name = name
        self.metadata = metadata
        self.remote_participants = {}
        self.local_participant = SimpleNamespace(publish_track=self._pub, publish_data=self._pub_data)
        self._handlers = {}
        self._connected = False

    async def _pub(self, *_a, **_kw):
        return None

    async def _pub_data(self, *_a, **_kw):
        return None

    def on(self, event: str, fn=None):
        if fn is not None:
            self._handlers[event] = fn
            return fn
        def _dec(f):
            self._handlers[event] = f
            return f
        return _dec

    def isconnected(self) -> bool:
        return self._connected

    async def disconnect(self) -> None:
        self._connected = False

    def trigger_disconnect(self) -> None:
        cb = self._handlers.get("disconnected")
        if cb:
            cb()


class _FakeJobContext:
    def __init__(self, room: _FakeRoom, job_id: str) -> None:
        self.room = room
        self.job = SimpleNamespace(id=job_id, metadata=room.metadata)

    async def connect(self, **_kw) -> None:
        self.room._connected = True


def _make_mm(tenant: str) -> ModelManager:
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
    mm.set_tenant_credential(tenant, ProviderType.OPENROUTER, "sk-test")

    async def _fake_chat(req):
        return ChatResponse(content="hi", model_id="openai/gpt-4o-mini", provider="openrouter", tool_calls=[ToolCall(id="tc-1", name="t1", arguments={})])

    mm.execute_chat_with_fallback = _fake_chat  # type: ignore[method-assign]
    return mm


@pytest.mark.integration
@pytest.mark.asyncio
async def test_session_api_dispatches_to_livekit_worker_entrypoint_and_releases_once(migration_url, runtime_url, monkeypatch):
    apply_schema_migrations(migration_url)
    auth = PrincipalAuthenticator()
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=auth)

    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-lk-{suffix}"
    agent_id = f"agent-lk-{suffix}"
    wid = f"worker-lk-{suffix}"
    mm = _make_mm(tenant)
    repo.upsert_agent(
        tenant,
        {"agent_id": agent_id, "name": "LK Agent", "model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True},
    )

    coord = WorkerCoordinator(worker_id=wid, tenant_id=tenant, model_repo=repo, max_capacity=2, heartbeat_interval_sec=5.0)
    coord.start()

    dispatched_payloads = []
    terminated_calls = []

    app = create_control_plane_app(
        deps=ControlPlaneDependencies(
            strict_mode=True,
            authenticator=auth,
            model_repo=repo,
            model_manager=mm,
            session_dispatcher=lambda p: dispatched_payloads.append(p),
            session_terminator=lambda t, s: terminated_calls.append((t, s)),
        ),
        enable_dev_simulation=False,
    )
    client = TestClient(app)
    hdr = {"Authorization": f"Bearer {mint_test_principal_token('user-1', tenant, ['agent:read', 'agent:write'])}"}

    # 1. Start session via API -> assigns worker & invokes dispatcher
    resp = client.post("/api/v1/sessions", headers=hdr, json={"agent_id": agent_id})
    assert resp.status_code == 200
    sess_info = resp.json()["session"]
    sid = sess_info["session_id"]
    assert len(dispatched_payloads) == 1
    assert dispatched_payloads[0]["session_id"] == sid

    # 2. Run nexus_voice_entrypoint with fake LiveKit JobContext (mocking rtc AudioSource/LocalAudioTrack/VAD)
    from src.core import livekit_agent as lk_mod
    monkeypatch.setattr(lk_mod.rtc, "Room", lambda: _FakeRoom(sess_info["livekit_room"], json.dumps(sess_info)))
    monkeypatch.setattr(
        lk_mod.rtc,
        "AudioSource",
        lambda **_kw: SimpleNamespace(clear_queue=lambda: None, aclose=lambda: asyncio.sleep(0), capture_frame=lambda f: asyncio.sleep(0)),
    )
    monkeypatch.setattr(lk_mod.rtc.LocalAudioTrack, "create_audio_track", lambda *_a: object())
    monkeypatch.setattr(lk_mod.silero.VAD, "load", lambda: (_ for _ in ()).throw(RuntimeError("skip onnx in unit test")))

    fake_room = _FakeRoom(sess_info["livekit_room"], json.dumps(sess_info))
    fake_ctx = _FakeJobContext(fake_room, job_id=f"job-{suffix}")
    worker_cfg = SimpleNamespace(
        env="production",
        strict_mode=True,
        stt_provider="deepgram",
        tts_provider="cartesia",
    )
    deps = WorkerRuntimeDependencies(
        config=worker_cfg,
        kms_provider=None,
        model_repo=repo,
        telephony_repo=None,
        model_manager=mm,
    )

    ep_task = asyncio.create_task(
        nexus_voice_entrypoint(fake_ctx, deps=deps, coordinator=coord, stt=_StubSTT(), tts=_StubTTS())
    )
    # Wait until session transitions RESERVED -> ACTIVE in PostgreSQL
    for _ in range(30):
        own = repo.get_agent_session_ownership(session_id=sid, tenant_id=tenant)
        if own and own["lifecycle_state"] == "ACTIVE":
            break
        await asyncio.sleep(0.02)
    own = repo.get_agent_session_ownership(session_id=sid, tenant_id=tenant)
    assert own is not None and own["lifecycle_state"] == "ACTIVE"
    assert repo.list_workers(tenant)[0]["active_sessions"] == 1

    # 3. Disconnect room -> worker terminates session & releases capacity exactly once
    fake_room.trigger_disconnect()
    await asyncio.wait_for(ep_task, timeout=5.0)
    own_end = repo.get_agent_session_ownership(session_id=sid, tenant_id=tenant)
    assert own_end is not None and own_end["lifecycle_state"] == "TERMINATED"
    assert repo.list_workers(tenant)[0]["active_sessions"] == 0

    # Duplicate end via API is idempotent and does not underflow active_sessions
    end_resp = client.post(f"/api/v1/sessions/{sid}/end", headers=hdr, json={"reason": "DUP"})
    assert end_resp.status_code == 200
    assert terminated_calls == [(tenant, sid)]
    assert repo.list_workers(tenant)[0]["active_sessions"] == 0

    await coord.shutdown()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_dispatch_failure_rollback_and_external_end_fences_active_session(migration_url, runtime_url):
    apply_schema_migrations(migration_url)
    auth = PrincipalAuthenticator()
    repo = PostgresModelRepository(runtime_url, master_kek=secrets.token_bytes(32), authenticator=auth)
    suffix = uuid.uuid4().hex[:8]
    tenant = f"tenant-rb-{suffix}"
    agent_id = f"agent-rb-{suffix}"
    wid = f"worker-rb-{suffix}"
    mm = _make_mm(tenant)
    repo.upsert_agent(
        tenant,
        {"agent_id": agent_id, "name": "RB", "model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": True},
    )
    coord = WorkerCoordinator(worker_id=wid, tenant_id=tenant, model_repo=repo, max_capacity=1, heartbeat_interval_sec=5.0)
    coord.start()

    # 1. Dispatch failure rolls back worker capacity and marks session FAILED
    def _boom(_payload):
        raise RuntimeError("LiveKit dispatch unreachable")

    app = create_control_plane_app(
        deps=ControlPlaneDependencies(
            strict_mode=True,
            authenticator=auth,
            model_repo=repo,
            model_manager=mm,
            session_dispatcher=_boom,
        ),
        enable_dev_simulation=False,
    )
    client = TestClient(app)
    hdr = {"Authorization": f"Bearer {mint_test_principal_token('user-1', tenant, ['agent:read', 'agent:write'])}"}
    fail_resp = client.post("/api/v1/sessions", headers=hdr, json={"agent_id": agent_id, "session_id": f"sid-fail-{suffix}"})
    assert fail_resp.status_code == 503
    assert repo.list_workers(tenant)[0]["active_sessions"] == 0
    own_fail = repo.get_agent_session_ownership(session_id=f"sid-fail-{suffix}", tenant_id=tenant)
    assert own_fail is not None and own_fail["lifecycle_state"] == "FAILED"

    # 2. External session termination fences active VoiceSession on next turn
    sid2 = f"sid-ext-{suffix}"
    repo.assign_session_to_worker(session_id=sid2, tenant_id=tenant, agent_id=agent_id, worker_id=wid)
    events = []
    sess = VoiceSession(
        session_id=sid2,
        tenant_id=tenant,
        agent_id=agent_id,
        stt=_StubSTT(),
        tts=_StubTTS(),
        disclosure_message="",
        on_event=lambda e: events.append(e),
        model_manager=mm,
        agent_config=None,
        model_repo=repo,
        runtime_mode=RuntimeConstructionMode.TEST_INJECTED,
        worker_id=wid,
        session_ownership_store=repo,
        claim_assigned_session=True,
    )
    await sess.start()
    repo.release_worker_session(session_id=sid2, tenant_id=tenant, agent_id=agent_id, worker_id=wid, reason="API_ENDED")
    await sess.process_user_turn("should be blocked")
    assert sess._lease_fenced is True
    assert sess._terminated is True
    assert any(e.payload.get("error_code") == "SESSION_OWNERSHIP_REVOKED" for e in events)

    await coord.shutdown()
