"""
Nexus Stage 3A: Complete Multi-Turn Mock Voice Conversation E2E Test
Exercises:
  Auth JWT -> POST /api/v1/sessions -> GET /api/token -> LiveKit SFU room ->
  LiveKitVoiceAgent + VoiceSession -> MockSTT.inject_transcript() (3 turns) ->
  ModelManager (MOCK_ALLOWED, no fallback) -> MockTTS -> LiveKit audio track ->
  PostgreSQL turn/event persistence -> GET /api/v1/sessions/{id}/history ->
  POST /api/v1/sessions/{id}/end -> worker capacity recovery -> 2nd session.
Runs against isolated `nexus_step2e_test` DB; never touches `nexus_telephony` or `worker-canary-01`.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List

import jwt as pyjwt
import psycopg
import pytest
from fastapi.testclient import TestClient
from livekit import api as lk_api, rtc

ROOT_DIR = Path(__file__).resolve().parents[1]
VOICE_AGENT_DIR = ROOT_DIR / "poc" / "voice-agent"
if str(VOICE_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(VOICE_AGENT_DIR))

from src.core.auth import DEFAULT_AUDIENCE, DEFAULT_ISSUER, InMemoryJTIRevocationStore, PrincipalAuthenticator
from src.core.livekit_agent import LiveKitVoiceAgent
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
from src.speech.mock_speech import MockSTT, MockTTS
from src.telephony.persistence import PostgresTelephonyRepository
from src.web.server import ControlPlaneDependencies, _tenant_room_prefix, create_control_plane_app


TEST_DB_NAME = "nexus_step2e_test"
ADMIN_CONN_BASE = "host=127.0.0.1 port=5433 user=nexus_admin dbname=postgres"
ADMIN_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_admin dbname={TEST_DB_NAME}"
APP_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_app dbname={TEST_DB_NAME}"
MAINT_TEST_DB_URL = f"host=127.0.0.1 port=5433 user=nexus_maintenance dbname={TEST_DB_NAME}"


@pytest.fixture(scope="module")
def isolated_stage3a_db():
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
    yield {
        "admin_url": ADMIN_TEST_DB_URL,
        "app_url": APP_TEST_DB_URL,
        "maint_url": MAINT_TEST_DB_URL,
    }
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


def _mint_jwt(signing_key: str, *, tenant_id: str, sub: str = "stage3a-user") -> str:
    now = int(time.time())
    return pyjwt.encode(
        {
            "sub": sub,
            "tenant_id": tenant_id,
            "permissions": ["agent:write", "agent:read", "voice:session:create", "voice:read"],
            "iss": DEFAULT_ISSUER,
            "aud": DEFAULT_AUDIENCE,
            "iat": now,
            "exp": now + 300,
            "jti": uuid.uuid4().hex,
        },
        signing_key,
        algorithm="HS256",
    )


async def test_stage3a_complete_3_turn_mock_voice_conversation_e2e(isolated_stage3a_db, monkeypatch):
    monkeypatch.setenv("NEXUS_ENV", "development")
    monkeypatch.setenv("NEXUS_STT_PROVIDER", "mock")
    monkeypatch.setenv("NEXUS_TTS_PROVIDER", "mock")
    monkeypatch.setenv("NEXUS_MODEL_EXECUTION_MODE", "MOCK_ALLOWED")
    monkeypatch.setenv("NEXUS_ALLOW_DIRECT_PROVIDER_FALLBACK", "false")
    monkeypatch.setenv("NEXUS_MASTER_KEK", "0123456789abcdef0123456789abcdef")
    monkeypatch.setenv("NEXUS_KMS_BACKEND", "local_dev")
    monkeypatch.setenv("LIVEKIT_URL", "ws://127.0.0.1:7880")
    monkeypatch.setenv("LIVEKIT_API_KEY", "devkey")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "secret")

    repo = PostgresModelRepository(
        pg_uri=isolated_stage3a_db["app_url"],
        maintenance_pg_uri=isolated_stage3a_db["maint_url"],
        master_kek=b"0123456789abcdef0123456789abcdef",
        use_pool=False,
    )
    t_repo = PostgresTelephonyRepository(
        conninfo=isolated_stage3a_db["app_url"],
        maintenance_conninfo=isolated_stage3a_db["maint_url"],
        crypto_engine=repo.crypto,
        use_pool=False,
    )

    tenant_id = "tenant-stage3a-mock"
    agent_id = "agent-stage3a-mock"
    worker_id = "worker-stage3a-01"

    mm = ModelManager(
        persistence=repo,
        execution_mode=ExecutionMode.MOCK_ALLOWED,
        allow_direct_provider_fallback=False,
    )
    mm.register_model(
        ModelMetadata(
            model_id="mock-voice-assistant",
            provider=ProviderType.MOCK,
            display_name="Mock Voice Assistant",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=32768,
            max_output_tokens=2048,
            pricing=ModelPricing(0.0, 0.0, 0.0),
            is_voice_certified=True,
        )
    )
    mm.set_tenant_allowlist(tenant_id, {"mock-voice-assistant"})
    mm.set_tenant_credential_mode(tenant_id, "CENTRAL")
    mm.set_tenant_allowed_credential_modes(tenant_id, {"CENTRAL"})
    mm.set_tenant_quota_usd(tenant_id, 10.0)

    repo.upsert_agent(
        tenant_id,
        {
            "agent_id": agent_id,
            "name": "Stage 3A Mock Agent",
            "system_prompt": "You are Nexus, a helpful voice assistant.",
            "model_id": "mock-voice-assistant",
            "credential_mode": "CENTRAL",
            "enabled": True,
        },
        actor_id="stage3a-test",
    )

    signing_key = secrets.token_hex(32)
    auth = PrincipalAuthenticator(signing_key=signing_key, revocation_store=InMemoryJTIRevocationStore())
    dispatched: List[Dict[str, Any]] = []
    terminated: List[Dict[str, Any]] = []

    coord = WorkerCoordinator(
        worker_id=worker_id,
        tenant_id=tenant_id,
        model_repo=repo,
        max_capacity=5,
    )
    coord.start()

    deps = ControlPlaneDependencies(
        model_repo=repo,
        telephony_repo=t_repo,
        model_manager=mm,
        authenticator=auth,
        stt_factory=MockSTT,
        tts_factory=MockTTS,
        session_dispatcher=lambda payload: dispatched.append(dict(payload)),
        session_terminator=lambda payload: terminated.append(dict(payload)),
        require_livekit_dispatch=True,
    )
    app = create_control_plane_app(deps)
    client = TestClient(app)

    jwt_a = _mint_jwt(signing_key, tenant_id=tenant_id)
    jwt_other = _mint_jwt(signing_key, tenant_id="tenant-other-3a")
    hdrs = {"Authorization": f"Bearer {jwt_a}"}

    # 1. Create session via authenticated API
    r_start = client.post("/api/v1/sessions", json={"tenant_id": tenant_id, "agent_id": agent_id}, headers=hdrs)
    assert r_start.status_code == 200, r_start.text
    sess_info = r_start.json()["session"]
    session_id = sess_info["session_id"]
    room_name = sess_info["livekit_room"]
    fencing_gen = sess_info["fencing_generation"]
    assert sess_info["worker_id"] == worker_id
    assert len(dispatched) == 1

    # 2. Fetch LiveKit token
    r_tok = client.get(f"/api/token?session_id={session_id}", headers=hdrs)
    assert r_tok.status_code == 200, r_tok.text
    tok_data = r_tok.json()
    caller_token = tok_data["token"]

    # Mint worker room token for local LiveKit SFU
    worker_room_token = (
        lk_api.AccessToken("devkey", "secret")
        .with_identity(f"nexus-agent-{session_id[:8]}")
        .with_grants(lk_api.VideoGrants(room_join=True, room=room_name))
        .to_jwt()
    )

    stt = MockSTT()
    tts = MockTTS()
    agent_events = []
    agent = LiveKitVoiceAgent(
        room_name=room_name,
        participant_identity=f"nexus-agent-{session_id[:8]}",
        tenant_id=tenant_id,
        agent_id=agent_id,
        stt=stt,
        tts=tts,
        system_prompt="You are Nexus, a helpful voice assistant.",
        disclosure_message="Hello, I am the Nexus AI voice assistant.",
        model_manager=mm,
        model_id="mock-voice-assistant",
        credential_mode="CENTRAL",
        telephony_repo=t_repo,
        model_repo=repo,
        worker_id=worker_id,
        session_ownership_store=repo,
        claim_assigned_session=True,
        session_id=session_id,
        fencing_generation=fencing_gen,
        on_event=lambda e: agent_events.append(e),
    )

    utterances = [
        "Hello, can you explain what Nexus does?",
        "How are tenant budgets enforced?",
        "Thank you, please summarize our conversation.",
    ]

    async def _run_e2e_room():
        caller_room = rtc.Room()
        worker_room = rtc.Room()
        subscribed_audio_tracks = []

        @caller_room.on("track_subscribed")
        def _on_sub(track, pub, part):
            subscribed_audio_tracks.append((part.identity, str(track.kind)))

        await worker_room.connect("ws://127.0.0.1:7880", worker_room_token)
        await agent.connect_and_start(worker_room)
        if agent.audio_track:
            await worker_room.local_participant.publish_track(agent.audio_track)
        await caller_room.connect("ws://127.0.0.1:7880", caller_token)

        # Wait for disclosure TTS & track subscription
        for _ in range(30):
            if len(subscribed_audio_tracks) >= 1:
                break
            await asyncio.sleep(0.1)
        assert len(subscribed_audio_tracks) >= 1

        # Execute 3 consecutive deterministic turns via MockSTT.inject_transcript
        for text in utterances:
            before_turns = len([m for m in agent.session.history if m["role"] == "assistant"])
            await agent.simulate_user_utterance(text)
            for _ in range(50):
                after_turns = len([m for m in agent.session.history if m["role"] == "assistant"])
                if after_turns > before_turns:
                    break
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.25)

        await caller_room.disconnect()
        await agent.disconnect(reason="E2E_COMPLETE")
        await worker_room.disconnect()
        return subscribed_audio_tracks

    tracks = await _run_e2e_room()
    assert len(tracks) >= 1

    # Verify 3 user turns + 3 assistant responses in VoiceSession.history
    user_msgs = [m for m in agent.session.history if m["role"] == "user"]
    asst_msgs = [m for m in agent.session.history if m["role"] == "assistant"]
    assert [m["content"] for m in user_msgs] == utterances
    assert len(asst_msgs) >= 3  # 3 turn responses (plus optional disclosure)

    # Verify ModelManager executed MockProviderAdapter 3 times with zero fallback
    assert len(mm.usage_records) == 3
    assert all(u.provider == "mock" and u.model_id == "mock-voice-assistant" for u in mm.usage_records)

    # Verify idempotent turn persistence (duplicate key does not create duplicate row)
    pre_dup_hist = client.get(f"/api/v1/sessions/{session_id}/history", headers=hdrs).json()
    pre_count = len(pre_dup_hist["turns"])
    repo.append_voice_turn(
        tenant_id=tenant_id,
        agent_id=agent_id,
        session_id=session_id,
        idempotency_key="turn-1:user",
        role="user",
        content=utterances[0],
    )

    # End session via API and verify cleanup & worker capacity recovery
    r_end = client.post(f"/api/v1/sessions/{session_id}/end", json={"reason": "e2e_done"}, headers=hdrs)
    assert r_end.status_code == 200, r_end.text

    own = repo.get_agent_session_ownership(session_id=session_id, tenant_id=tenant_id)
    assert own["lifecycle_state"] == "TERMINATED"

    workers = repo.list_workers(tenant_id=tenant_id)
    wrk_row = next(w for w in workers if w["worker_id"] == worker_id)
    assert wrk_row["lifecycle_state"] == "HEALTHY"
    assert wrk_row["active_sessions"] == 0

    # Tenant-scoped history API returns ordered turns; cross-tenant is rejected
    r_hist = client.get(f"/api/v1/sessions/{session_id}/history", headers=hdrs)
    assert r_hist.status_code == 200
    turns = r_hist.json()["turns"]
    assert len(turns) == pre_count
    persisted_users = [t for t in turns if t["role"] == "user"]
    persisted_assts = [t for t in turns if t["role"] == "assistant"]
    assert [t["content"] for t in persisted_users] == utterances
    assert len(persisted_assts) >= 3

    r_cross = client.get(f"/api/v1/sessions/{session_id}/history", headers={"Authorization": f"Bearer {jwt_other}"})
    assert r_cross.status_code in (403, 404)

    # Verify worker accepts a subsequent session
    r_start2 = client.post("/api/v1/sessions", json={"tenant_id": tenant_id, "agent_id": agent_id}, headers=hdrs)
    assert r_start2.status_code == 200
    sid2 = r_start2.json()["session"]["session_id"]
    assert client.post(f"/api/v1/sessions/{sid2}/end", json={"reason": "done2"}, headers=hdrs).status_code == 200

    await coord.shutdown()
    t_repo.close()
    repo.close()
