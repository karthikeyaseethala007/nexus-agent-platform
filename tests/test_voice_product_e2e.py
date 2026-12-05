"""
End-to-End Voice Product Journey Tests.
Covers the complete user-facing voice experience across Control-Plane API,
PostgreSQL persistence, WorkerCoordinator, VoiceSession, Speech, ModelManager, and MCP/n8n tools.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import uuid
import psycopg
import pytest
from fastapi.testclient import TestClient

from conftest import mint_test_principal_token
from src.core.agent_config import resolve_authorized_agent_config
from src.core.auth import PrincipalAuthenticator
from src.core.config_schema import RuntimeConstructionMode
from src.core.events import VoiceEventType
from src.core.livekit_worker import WorkerCoordinator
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
from src.core.session import ConversationState, VoiceSession
from src.speech.base import BaseSTT, BaseTTS, STTResult, TTSAudioChunk
from src.tools.mcp_bridge import MCPToolBridge, TenantScopedMCPRegistry
from src.tools.n8n_bridge import N8NWorkflowBridge
from src.web.server import ControlPlaneDependencies, create_control_plane_app


class _ScriptedSTT(BaseSTT):
    def __init__(self, results=None, fail_stream: bool = False):
        self._results = list(results or [])
        self._fail_stream = fail_stream

    async def initialize(self) -> None:
        pass

    async def push_audio(self, chunk: bytes) -> None:
        pass

    async def stream_results(self):
        if self._fail_stream:
            raise RuntimeError("Deepgram stream disconnected")
        for r in self._results:
            yield r
            await asyncio.sleep(0)

    async def close(self) -> None:
        pass


class _ControllableTTS(BaseTTS):
    def __init__(self, *, slow_chunks: bool = False, fail_tts: bool = False):
        self.slow_chunks = slow_chunks
        self.fail_tts = fail_tts
        self.interrupted = False
        self.started = asyncio.Event()

    async def initialize(self) -> None:
        pass

    async def synthesize_stream(self, text: str):
        if self.fail_tts:
            raise RuntimeError("Cartesia synthesis error")
        self.started.set()
        for i in range(4):
            if self.interrupted:
                break
            yield TTSAudioChunk(audio_bytes=b"\x00\x01" * 160, sample_rate=24000, is_final=(i == 3))
            if self.slow_chunks:
                await asyncio.sleep(0.2)

    async def interrupt(self) -> None:
        self.interrupted = True

    async def close(self) -> None:
        pass


def _build_mm(tenant: str, tool_calls=None, *, fail_llm: bool = False) -> ModelManager:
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
    mm.set_tenant_credential(tenant, ProviderType.OPENROUTER, "sk-test-key")

    async def _fake_chat(req):
        if fail_llm:
            raise RuntimeError("OpenRouter 503")
        return ChatResponse(
            content="Your store hours are 9am to 5pm.",
            model_id="openai/gpt-4o-mini",
            provider="openrouter",
            tool_calls=list(tool_calls or []),
        )

    mm.execute_chat_with_fallback = _fake_chat  # type: ignore[method-assign]
    return mm


@pytest.mark.integration
@pytest.mark.asyncio
async def test_01_02_03_04_13_14_15_full_voice_journey_api_and_restart_persistence(migration_url, runtime_url):
    apply_schema_migrations(migration_url)
    auth = PrincipalAuthenticator()
    kek = secrets.token_bytes(32)
    repo = PostgresModelRepository(runtime_url, master_kek=kek, authenticator=auth)

    suffix = uuid.uuid4().hex[:8]
    tenant_a = f"tenant-vp-a-{suffix}"
    tenant_b = f"tenant-vp-b-{suffix}"
    agent_id = f"agent-vp-{suffix}"
    disabled_agent_id = f"agent-dis-{suffix}"
    wid = f"worker-vp-{suffix}"

    mm = _build_mm(
        tenant_a,
        [
            ToolCall(id=f"tc-mcp-{suffix}", name="get_hours", arguments={}),
            ToolCall(id=f"tc-n8n-{suffix}", name="n8n:log_call", arguments={"summary": "hours"}),
            ToolCall(id=f"tc-app-{suffix}", name="n8n:wire_transfer", arguments={"amount": 500}),
            ToolCall(id=f"tc-deny-{suffix}", name="n8n:unknown_wf", arguments={}),
        ],
    )
    app = create_control_plane_app(
        deps=ControlPlaneDependencies(strict_mode=True, authenticator=auth, model_repo=repo, model_manager=mm),
        enable_dev_simulation=False,
    )
    client = TestClient(app)

    hdr_a = {"Authorization": f"Bearer {mint_test_principal_token('user-a', tenant_a, ['agent:read', 'agent:write'])}"}
    hdr_b = {"Authorization": f"Bearer {mint_test_principal_token('user-b', tenant_b, ['agent:read', 'agent:write'])}"}

    # Setup enabled + disabled agents
    repo.upsert_agent(
        tenant_a,
        {
            "agent_id": agent_id,
            "name": "Voice Product Agent",
            "model_id": "openai/gpt-4o-mini",
            "credential_mode": "TENANT",
            "enabled": True,
            "voice_config": {
                "enabled_tools": ["get_hours"],
                "mcp_servers": ["srv-1"],
                "n8n_workflows": ["log_call", "wire_transfer"],
                "n8n_webhook_url": "https://n8n.example.com/hook",
                "n8n_workflow_policies": {
                    "log_call": {"enabled": True, "risk_level": "low", "requires_human_approval": False},
                    "wire_transfer": {"enabled": True, "risk_level": "high", "requires_human_approval": True},
                },
            },
        },
    )
    repo.upsert_agent(
        tenant_a,
        {"agent_id": disabled_agent_id, "name": "Disabled", "model_id": "openai/gpt-4o-mini", "credential_mode": "TENANT", "enabled": False},
    )

    # Disabled agent rejected by POST /api/v1/sessions
    assert client.post("/api/v1/sessions", headers=hdr_a, json={"agent_id": disabled_agent_id}).status_code == 403
    # Tenant spoofing rejected
    assert client.post("/api/v1/sessions", headers=hdr_a, json={"agent_id": agent_id, "tenant_id": tenant_b}).status_code == 403
    # Capacity exhaustion (no workers registered yet) -> 503
    assert client.post("/api/v1/sessions", headers=hdr_a, json={"agent_id": agent_id}).status_code == 503

    # Register worker with capacity=1 and start session via API
    coord = WorkerCoordinator(worker_id=wid, tenant_id=tenant_a, model_repo=repo, max_capacity=1, heartbeat_interval_sec=5.0)
    coord.start()
    started = client.post("/api/v1/sessions", headers=hdr_a, json={"agent_id": agent_id})
    assert started.status_code == 200
    s_data = started.json()["session"]
    sid = s_data["session_id"]
    assert s_data["worker_id"] == wid
    assert "api_secret" not in started.text

    # Capacity exhaustion for 2nd session
    assert client.post("/api/v1/sessions", headers=hdr_a, json={"agent_id": agent_id}).status_code == 503

    # Cross-tenant session access denied
    assert client.get(f"/api/v1/sessions/{sid}", headers=hdr_b).status_code == 404
    assert client.get(f"/api/v1/sessions/{sid}/history", headers=hdr_b).status_code == 404
    assert client.post(f"/api/v1/sessions/{sid}/end", headers=hdr_b).status_code == 404

    # Run VoiceSession with streaming STT + ModelManager + MCP/n8n + TTS + PII redaction
    cfg = resolve_authorized_agent_config(tenant_id=tenant_a, agent_id=agent_id, model_repo=repo, model_manager=mm, strict_mode=True)
    reg = TenantScopedMCPRegistry()
    reg.register_server_tools(
        tenant_id=tenant_a,
        server_id="srv-1",
        tools={"get_hours": {"manifest": {"description": "Hours", "risk_level": "read_only", "requires_out_of_band_auth": False}, "handler": lambda: {"open": "9-5"}}},
    )
    mcp = MCPToolBridge(enabled_tools=["get_hours"], registry=reg, strict_mode=True)
    n8n = N8NWorkflowBridge(
        webhook_url="https://n8n.example.com/hook",
        mock_mode=False,
        signing_secret="z" * 32,
        strict_mode=True,
        http_transport=lambda req, t: b'{"status":"ok"}',
    )
    stt = _ScriptedSTT([STTResult(text="My email is alice@example.com, what are your hours?", is_final=True, confidence=0.98, end_of_turn=True)])
    tts = _ControllableTTS()

    session = VoiceSession(
        session_id=sid,
        tenant_id=tenant_a,
        agent_id=agent_id,
        stt=stt,
        tts=tts,
        disclosure_message="",
        model_manager=mm,
        agent_config=cfg,
        mcp_bridge=mcp,
        n8n_bridge=n8n,
        model_repo=repo,
        runtime_mode=RuntimeConstructionMode.PRODUCTION,
        worker_id=wid,
        session_ownership_store=repo,
        claim_assigned_session=True,
        strict_mode=True,
    )
    await session.start()
    await asyncio.sleep(0.1)  # allow _consume_stt_stream to process scripted STT turn

    assert len(session.last_tool_results) == 4
    assert session.last_tool_results[0]["status"] == "COMMITTED"
    assert session.last_tool_results[1]["status"] == "COMMITTED"
    assert session.last_tool_results[2]["status"] == "PENDING_APPROVAL"
    assert session.last_tool_results[3]["status"] == "DENIED"

    # Idempotency: retrying same turn_idempotency_key does not duplicate assistant messages
    dup1 = repo.append_voice_turn(tenant_id=tenant_a, agent_id=agent_id, session_id=sid, idempotency_key="retry-1", role="assistant", content="Once.")
    dup2 = repo.append_voice_turn(tenant_id=tenant_a, agent_id=agent_id, session_id=sid, idempotency_key="retry-1", role="assistant", content="Once.")
    assert dup1["deduplicated"] is False and dup2["deduplicated"] is True

    # End session via API and verify worker capacity released
    ended = client.post(f"/api/v1/sessions/{sid}/end", headers=hdr_a, json={"reason": "USER_DONE"})
    assert ended.status_code == 200
    assert repo.list_workers(tenant_a)[0]["active_sessions"] == 0

    # Simulate process restart: new repository instance retrieves persisted ordered history + PII redaction
    repo_restarted = PostgresModelRepository(runtime_url, master_kek=kek, authenticator=auth)
    hist = repo_restarted.get_voice_session_history(tenant_id=tenant_a, session_id=sid)
    assert hist is not None
    assert hist["session"]["lifecycle_state"] == "TERMINATED"
    assert len(hist["turns"]) >= 5
    assert "alice@example.com" not in json.dumps(hist)
    assert [t["seq_no"] for t in hist["turns"]] == sorted(t["seq_no"] for t in hist["turns"])

    await coord.shutdown()


@pytest.mark.asyncio
async def test_07_08_09_10_stt_llm_tts_failures_and_barge_in():
    # 7. STT failure emits STT_PROVIDER_ERROR
    stt_events = []
    s_stt = VoiceSession(
        session_id="s-stt",
        tenant_id="t1",
        agent_id="a1",
        stt=_ScriptedSTT(fail_stream=True),
        tts=_ControllableTTS(),
        disclosure_message="",
        on_event=lambda e: stt_events.append(e),
    )
    await s_stt.start()
    await asyncio.sleep(0.05)
    assert any(e.payload.get("error_code") == "STT_PROVIDER_ERROR" for e in stt_events)
    await s_stt.terminate()

    # 8. LLM failure emits LLM_PROVIDER_ERROR
    llm_events = []
    mm_fail = _build_mm("t1", fail_llm=True)
    s_llm = VoiceSession(
        session_id="s-llm",
        tenant_id="t1",
        agent_id="a1",
        stt=_ScriptedSTT(),
        tts=_ControllableTTS(),
        disclosure_message="",
        on_event=lambda e: llm_events.append(e),
        model_manager=mm_fail,
        model_id="openai/gpt-4o-mini",
        credential_mode="TENANT",
    )
    await s_llm.start()
    await s_llm.process_user_turn("hello")
    assert any(e.payload.get("error_code") == "LLM_PROVIDER_ERROR" for e in llm_events)
    await s_llm.terminate()

    # 9. TTS failure emits TTS_PROVIDER_ERROR and restores LISTENING
    tts_events = []
    s_tts = VoiceSession(
        session_id="s-tts",
        tenant_id="t1",
        agent_id="a1",
        stt=_ScriptedSTT(),
        tts=_ControllableTTS(fail_tts=True),
        disclosure_message="",
        on_event=lambda e: tts_events.append(e),
    )
    await s_tts.start()
    await s_tts.speak("Hello caller")
    assert any(e.payload.get("error_code") == "TTS_PROVIDER_ERROR" for e in tts_events)
    assert s_tts.state == ConversationState.LISTENING
    await s_tts.terminate()

    # 10. User interruption (barge-in) cancels active TTS task and calls tts.interrupt()
    barge_events = []
    tts_slow = _ControllableTTS(slow_chunks=True)
    s_barge = VoiceSession(
        session_id="s-barge",
        tenant_id="t1",
        agent_id="a1",
        stt=_ScriptedSTT(),
        tts=tts_slow,
        disclosure_message="",
        on_event=lambda e: barge_events.append(e),
    )
    await s_barge.start()
    speak_task = asyncio.create_task(s_barge.speak("Long response that will be interrupted"))
    await tts_slow.started.wait()
    await s_barge.handle_user_speech_start()
    await speak_task
    assert tts_slow.interrupted is True
    assert s_barge.state == ConversationState.INTERRUPTED
    assert any(e.event_type == VoiceEventType.BARGE_IN_TRIGGERED for e in barge_events)
    await s_barge.terminate()
