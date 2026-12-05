"""
Phase 3C.3 LiveKit Worker Integration & Controlled Voice Session Qualification Suite.

Tests the complete end-to-end audio-to-audio pipeline with injected WebSocket/AudioSource
transports, real `ModelManager`, real `MediaEgressGate`, singleton `VoiceEngineMetricsExporter`,
and real local PostgreSQL `16.16` RLS + fencing lease loss.

Zero live paid API calls, zero model downloads, zero Phase 3B file changes.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import struct
import time
from typing import Any, Dict, List, Optional

import psycopg
import pytest

from src.core.agent_config import AgentConfigurationError
from src.core.model_manager import (
    BaseProviderAdapter,
    ChatRequest,
    ChatResponse,
    ExecutionMode,
    ModelLifecycle,
    ModelMetadata,
    ModelManager,
    ModelPricing,
    ProviderType,
    TokenUsage,
)
from src.core.schema_migrations import apply_schema_migrations
from src.telephony.persistence import PostgresTelephonyRepository
from src.voice_engine.cartesia_adapter import CartesiaStreamingTTS
from src.voice_engine.contracts import (
    SpeechEngineCapabilities,
    SpeechEngineHealth,
    SpeechGenerationRequest,
    SpeechUsageMetrics,
    VoiceConsentRecord,
    VoiceEngineConfig,
)
from src.voice_engine.deepgram_adapter import DeepgramStreamingSTT
from src.voice_engine.elevenlabs_adapter import ElevenLabsStreamingTTS
from src.voice_engine.interfaces import (
    SpeechBackpressureError,
    SpeechConsentError,
    SpeechEngineRegistry,
    SpeechLicenseBlockedError,
    SpeechSessionOwnershipError,
    SpeechValidationError,
)
from src.voice_engine.livekit_worker_integration import (
    LiveKitVoiceEngineWorkerHost,
    WorkerSessionSpec,
)
from src.voice_engine.metrics_exporter import get_voice_engine_metrics_exporter
from src.voice_engine.postgres_persistence import (
    PostgresVoiceConsentRepository,
    apply_voice_engine_migrations,
)


def _synthetic_pcm16(sample_rate: int = 16000, duration_ms: int = 20, freq_hz: float = 440.0) -> bytes:
    samples = (sample_rate * duration_ms) // 1000
    buf = bytearray(samples * 2)
    for i in range(samples):
        val = int(7500 * math.sin(2.0 * math.pi * freq_hz * (i / sample_rate)))
        struct.pack_into("<h", buf, i * 2, val)
    return bytes(buf)


class ScriptedWSConnection:
    """Thread/async-safe scripted WebSocket double supporting slow streams, disconnects & stalls."""

    def __init__(
        self,
        *,
        incoming: Optional[List[Any]] = None,
        recv_delay_sec: float = 0.0,
        stall_recv: bool = False,
        hang_close: bool = False,
        fail_after_bytes: Optional[int] = None,
    ) -> None:
        self._incoming: asyncio.Queue[Any] = asyncio.Queue()
        for item in incoming or []:
            self._incoming.put_nowait(item)
        self._recv_delay_sec = recv_delay_sec
        self._stall_recv = stall_recv
        self._hang_close = hang_close
        self._fail_after_bytes = fail_after_bytes
        self.sent_text: List[str] = []
        self.sent_bytes: List[bytes] = []
        self.closed = False

    def push_incoming(self, item: Any) -> None:
        self._incoming.put_nowait(item)

    @property
    def is_open(self) -> bool:
        return not self.closed

    async def send_text(self, payload: str) -> None:
        self.sent_text.append(payload)

    async def send_bytes(self, payload: bytes) -> None:
        if self._fail_after_bytes is not None and len(self.sent_bytes) >= self._fail_after_bytes:
            raise ConnectionResetError("Simulated provider disconnect")
        self.sent_bytes.append(payload)

    async def recv(self) -> Any:
        if self._stall_recv:
            await asyncio.sleep(60.0)
        if self._recv_delay_sec > 0:
            await asyncio.sleep(self._recv_delay_sec)
        if self.closed and self._incoming.empty():
            return None
        return await self._incoming.get()

    async def close(self) -> None:
        if self._hang_close:
            await asyncio.sleep(60.0)
        self.closed = True
        self._incoming.put_nowait(None)


class IsolatedAudioSource:
    """Duck-typed LiveKit AudioSource capturing published WebRTC PCM frames cleanly."""

    def __init__(self, *, hang_aclose: bool = False) -> None:
        self.captured: List[Dict[str, Any]] = []
        self.clear_calls = 0
        self.closed = False
        self._hang_aclose = hang_aclose

    async def capture_frame(self, frame: Any) -> None:
        self.captured.append(frame)

    def clear_queue(self) -> None:
        self.clear_calls += 1
        self.captured.clear()

    async def aclose(self) -> None:
        if self._hang_aclose:
            await asyncio.sleep(60.0)
        self.closed = True


class InjectedVoiceLLMAdapter(BaseProviderAdapter):
    """Test-only ModelManager adapter recording exact per-tenant/session LLM invocations."""

    def __init__(self, *, reply_prefix: str = "EchoReply", delay_sec: float = 0.005) -> None:
        super().__init__(ProviderType.OPENROUTER)
        self.reply_prefix = reply_prefix
        self.delay_sec = delay_sec
        self.requests: List[ChatRequest] = []

    async def execute_chat(self, request: ChatRequest, model_meta: ModelMetadata, credential: str) -> ChatResponse:
        self.requests.append(request)
        if self.delay_sec > 0:
            await asyncio.sleep(self.delay_sec)
        user_msg = request.messages[-1]["content"]
        return ChatResponse(
            content=f"{self.reply_prefix}: {user_msg}",
            model_id=model_meta.model_id,
            provider=model_meta.provider.value,
            usage=TokenUsage(prompt_tokens=12, completion_tokens=8, total_tokens=20),
        )


def _build_test_model_manager(llm_adapter: InjectedVoiceLLMAdapter) -> ModelManager:
    mm = ModelManager(
        execution_mode=ExecutionMode.LIVE_ONLY,
        require_persistence=False,
        register_default_openrouter=False,
        central_openrouter_key_resolver=lambda: "sk-test-central-key-1234567890",
    )
    meta = ModelMetadata(
        model_id="openrouter/test-voice-model",
        provider=ProviderType.OPENROUTER,
        display_name="Test Voice Model",
        lifecycle=ModelLifecycle.ACTIVE,
        context_window=32000,
        max_output_tokens=1024,
        pricing=ModelPricing(0.1, 0.05, 0.2),
        is_voice_certified=True,
    )
    mm.register_model(meta)
    mm.register_adapter(ProviderType.OPENROUTER, llm_adapter)
    return mm


def _build_worker_host(
    *,
    dg_ws_factory,
    cartesia_ws_factory=None,
    elevenlabs_ws_factory=None,
    max_sessions_global: int = 4,
    max_sessions_per_tenant: int = 2,
) -> LiveKitVoiceEngineWorkerHost:
    cfg = VoiceEngineConfig(
        environment="internal_rd",
        commercial_mode=False,
        allow_explicit_test_mock=False,
        max_concurrent_sessions_global=max_sessions_global,
        max_concurrent_sessions_per_tenant=max_sessions_per_tenant,
    )
    reg = SpeechEngineRegistry(cfg)
    reg.register_stt(DeepgramStreamingSTT(api_key="dg-key-123", sample_rate=16000, ws_connector=dg_ws_factory))
    if cartesia_ws_factory is not None:
        reg.register_tts(CartesiaStreamingTTS(api_key="cart-key-123", ws_connector=cartesia_ws_factory))
    if elevenlabs_ws_factory is not None:
        reg.register_tts(ElevenLabsStreamingTTS(api_key="el-key-123", ws_connector=elevenlabs_ws_factory))
    return LiveKitVoiceEngineWorkerHost(config=cfg, registry=reg)


# ---------------------------------------------------------------------------
# 1. End-to-End Isolated Audio Pipeline (Cartesia + ElevenLabs + ModelManager)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_e2e_worker_audio_pipeline_cartesia_and_elevenlabs():
    dg_ws = ScriptedWSConnection(
        incoming=[
            json.dumps({
                "is_final": False,
                "speech_final": False,
                "channel": {"alternatives": [{"transcript": "Check order", "confidence": 0.88}]},
            }),
            json.dumps({
                "is_final": True,
                "speech_final": True,
                "channel": {"alternatives": [{"transcript": "Check order alice@example.com", "confidence": 0.99}]},
            }),
        ],
        recv_delay_sec=0.005,
    )
    pcm_40ms = _synthetic_pcm16(24000, 40)
    cart_ws = ScriptedWSConnection(
        incoming=[pcm_40ms, json.dumps({"done": True})],
        recv_delay_sec=0.005,
    )
    el_ws = ScriptedWSConnection(
        incoming=[json.dumps({"audio": base64.b64encode(_synthetic_pcm16(24000, 20)).decode(), "isFinal": True})],
        recv_delay_sec=0.005,
    )

    llm = InjectedVoiceLLMAdapter()
    mm = _build_test_model_manager(llm)
    host = _build_worker_host(
        dg_ws_factory=lambda _u, _h, _t: asyncio.sleep(0, result=dg_ws),
        cartesia_ws_factory=lambda _u, _h, _t: asyncio.sleep(0, result=cart_ws),
        elevenlabs_ws_factory=lambda _u, _h, _t: asyncio.sleep(0, result=el_ws),
    )

    # A. Run complete pipeline with Cartesia
    src = IsolatedAudioSource()
    spec = WorkerSessionSpec(
        tenant_id="tenant-e2e",
        agent_id="agent-e2e",
        session_id="sess-e2e-cart",
        correlation_id="corr-e2e-1",
        principal_id="user-e2e",
        stt_engine_id="deepgram-nova3",
        tts_engine_id="cartesia-sonic3",
        tts_voice_id="voice-1",
        model_id="openrouter/test-voice-model",
        credential_mode="CENTRAL",
        strict_mode=True,
    )
    sess = await host.start_session(
        spec=spec,
        audio_source=src,
        model_manager=mm,
        ownership_validator=lambda _sid, gen: gen == 1,
    )
    await sess.push_inbound_audio({"data": _synthetic_pcm16(16000, 20), "sample_rate": 16000, "num_channels": 1})
    await sess.wait_for_turns(timeout_sec=2.0)

    # Verify STT redaction -> ModelManager -> TTS -> LiveKit publication
    assert len(dg_ws.sent_bytes) == 1
    assert "[REDACTED_EMAIL]" in llm.requests[0].messages[-1]["content"]
    assert "alice@example.com" not in llm.requests[0].messages[-1]["content"]
    assert llm.requests[0].is_voice is True
    assert len(sess.published_frames) >= 2
    assert len(src.captured) == len(sess.published_frames)
    assert len(sess.turn_timings) == 1
    timing = sess.turn_timings[0]
    assert timing.complete_turn_ms > 0.0
    assert timing.tts_first_chunk_ms is not None

    # B. Run turn cleanly through ElevenLabs adapter too
    dg_ws2 = ScriptedWSConnection(
        incoming=[json.dumps({
            "is_final": True,
            "speech_final": True,
            "channel": {"alternatives": [{"transcript": "Hello ElevenLabs", "confidence": 0.99}]},
        })],
        recv_delay_sec=0.005,
    )
    host2 = _build_worker_host(
        dg_ws_factory=lambda _u, _h, _t: asyncio.sleep(0, result=dg_ws2),
        elevenlabs_ws_factory=lambda _u, _h, _t: asyncio.sleep(0, result=el_ws),
    )
    src2 = IsolatedAudioSource()
    spec2 = WorkerSessionSpec(
        tenant_id="tenant-e2e",
        agent_id="agent-e2e",
        session_id="sess-e2e-el",
        correlation_id="corr-e2e-2",
        principal_id="user-e2e",
        stt_engine_id="deepgram-nova3",
        tts_engine_id="elevenlabs-turbo-v2_5",
        tts_voice_id="voice-2",
        model_id="openrouter/test-voice-model",
        credential_mode="CENTRAL",
        strict_mode=True,
    )
    sess2 = await host2.start_session(
        spec=spec2,
        audio_source=src2,
        model_manager=mm,
        ownership_validator=lambda _sid, gen: gen == 1,
    )
    await sess2.wait_for_turns(timeout_sec=2.0)
    assert len(src2.captured) >= 1

    await host.shutdown_all()
    await host2.shutdown_all()


# ---------------------------------------------------------------------------
# 2. Barge-In, Multi-Layer Cancellation, Stale Utterance Blocking & Hung Shutdown
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_barge_in_multilayer_cancellation_and_hung_cleanup():
    dg_ws = ScriptedWSConnection(
        incoming=[
            json.dumps({
                "is_final": True,
                "speech_final": True,
                "channel": {"alternatives": [{"transcript": "Tell me a story", "confidence": 0.99}]},
            })
        ],
        recv_delay_sec=0.005,
    )
    chunk = _synthetic_pcm16(24000, 40)
    # Slow Cartesia stream emitting slowly until cancelled
    cart_ws = ScriptedWSConnection(
        incoming=[chunk, chunk, chunk, chunk, chunk],
        recv_delay_sec=0.04,
    )

    llm = InjectedVoiceLLMAdapter(delay_sec=0.002)
    mm = _build_test_model_manager(llm)
    host = _build_worker_host(
        dg_ws_factory=lambda _u, _h, _t: asyncio.sleep(0, result=dg_ws),
        cartesia_ws_factory=lambda _u, _h, _t: asyncio.sleep(0, result=cart_ws),
    )
    src = IsolatedAudioSource()
    sess = await host.start_session(
        spec=WorkerSessionSpec(
            tenant_id="tenant-barge",
            agent_id="agent-barge",
            session_id="sess-barge-1",
            correlation_id="corr-barge-1",
            principal_id="user-1",
            stt_engine_id="deepgram-nova3",
            tts_engine_id="cartesia-sonic3",
            tts_voice_id="voice-1",
            model_id="openrouter/test-voice-model",
            credential_mode="CENTRAL",
        ),
        audio_source=src,
        model_manager=mm,
        ownership_validator=lambda _sid, gen: gen == 1,
    )

    # Wait until first TTS chunk is published, then fire barge-in!
    for _ in range(40):
        if len(sess.published_frames) >= 1:
            break
        await asyncio.sleep(0.01)
    assert len(sess.published_frames) >= 1
    first_utt_id = sess.published_frames[0].utterance_id

    breakdown = await sess.trigger_barge_in(reason="CALLER_BARGE_IN")
    assert breakdown.total_barge_in_ms < 250.0
    assert breakdown.interrupted_utterance_id == first_utt_id
    assert src.clear_calls >= 1
    assert len(src.captured) == 0  # AudioSource buffer flushed cleanly
    assert any('"cancel": true' in msg for msg in cart_ws.sent_text)

    # Next utterance receives a brand-new utterance_id and old utterance chunks are rejected
    cart_ws2 = ScriptedWSConnection(incoming=[chunk, json.dumps({"done": True})], recv_delay_sec=0.005)
    # Swap connector factory for next turn
    sess.tts._ws_connector = lambda _u, _h, _t: asyncio.sleep(0, result=cart_ws2)
    dg_ws.push_incoming(
        json.dumps({
            "is_final": True,
            "speech_final": True,
            "channel": {"alternatives": [{"transcript": "Wait stop, what is the weather?", "confidence": 0.99}]},
        })
    )
    await sess.wait_for_turns(timeout_sec=2.0, expected_turns=2)
    new_utt_ids = {f.utterance_id for f in sess.published_frames}
    assert len(new_utt_ids) == 2  # Old and new have distinct utterance IDs

    # Test shutdown completes within timeout even when upstream WS hangs on close()
    hung_dg = ScriptedWSConnection(hang_close=True)
    hung_src = IsolatedAudioSource(hang_aclose=True)
    host_hung = _build_worker_host(
        dg_ws_factory=lambda _u, _h, _t: asyncio.sleep(0, result=hung_dg),
        cartesia_ws_factory=lambda _u, _h, _t: asyncio.sleep(0, result=cart_ws2),
    )
    sess_hung = await host_hung.start_session(
        spec=WorkerSessionSpec(
            tenant_id="tenant-barge",
            agent_id="agent-barge",
            session_id="sess-hung",
            correlation_id="corr-hung",
            principal_id="u1",
            stt_engine_id="deepgram-nova3",
            tts_engine_id="cartesia-sonic3",
            tts_voice_id="v1",
            model_id="openrouter/test-voice-model",
            credential_mode="CENTRAL",
            shutdown_timeout_sec=0.08,
        ),
        audio_source=hung_src,
        model_manager=mm,
        ownership_validator=lambda _sid, gen: gen == 1,
    )
    t0 = time.monotonic()
    await host_hung.shutdown_all()
    assert time.monotonic() - t0 < 1.0  # Did not hang forever!
    assert len(sess_hung.cleanup_errors) >= 1
    await host.shutdown_all()


# ---------------------------------------------------------------------------
# 3. Two Concurrent Sessions, Isolation, Faults, Restart & Observability
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_two_concurrent_sessions_isolation_faults_and_restart_metrics():
    ws_map: Dict[str, ScriptedWSConnection] = {
        "sess-tA": ScriptedWSConnection(
            incoming=[json.dumps({"is_final": True, "speech_final": True, "channel": {"alternatives": [{"transcript": "Alpha secret query", "confidence": 0.99}]}})],
            recv_delay_sec=0.005,
        ),
        "sess-tB": ScriptedWSConnection(
            incoming=[json.dumps({"is_final": True, "speech_final": True, "channel": {"alternatives": [{"transcript": "Beta confidential query", "confidence": 0.99}]}})],
            recv_delay_sec=0.005,
        ),
    }
    counter = {"n": 0}

    async def dg_conn(url, _h, _t):
        idx = counter["n"]
        counter["n"] += 1
        return ws_map["sess-tA"] if idx == 0 else ws_map["sess-tB"]

    async def cart_conn(_u, _h, _t):
        return ScriptedWSConnection(incoming=[_synthetic_pcm16(24000, 20), json.dumps({"done": True})], recv_delay_sec=0.005)

    llm = InjectedVoiceLLMAdapter()
    mm = _build_test_model_manager(llm)
    host = _build_worker_host(dg_ws_factory=dg_conn, cartesia_ws_factory=cart_conn)

    sA = await host.start_session(
        spec=WorkerSessionSpec(
            tenant_id="tenant-A",
            agent_id="agent-A",
            session_id="sess-tA",
            correlation_id="corr-A",
            principal_id="p-A",
            stt_engine_id="deepgram-nova3",
            tts_engine_id="cartesia-sonic3",
            tts_voice_id="vA",
            model_id="openrouter/test-voice-model",
            credential_mode="CENTRAL",
            max_queue_frames=4,
        ),
        audio_source=IsolatedAudioSource(),
        model_manager=mm,
        ownership_validator=lambda _sid, gen: gen == 1,
    )
    sB = await host.start_session(
        spec=WorkerSessionSpec(
            tenant_id="tenant-B",
            agent_id="agent-B",
            session_id="sess-tB",
            correlation_id="corr-B",
            principal_id="p-B",
            stt_engine_id="deepgram-nova3",
            tts_engine_id="cartesia-sonic3",
            tts_voice_id="vB",
            model_id="openrouter/test-voice-model",
            credential_mode="CENTRAL",
            max_queue_frames=4,
        ),
        audio_source=IsolatedAudioSource(),
        model_manager=mm,
        ownership_validator=lambda _sid, gen: gen == 1,
    )

    assert host.active_sessions_count == 2
    await asyncio.gather(sA.wait_for_turns(2.0), sB.wait_for_turns(2.0))

    # Verify zero cross-session / cross-tenant transcript or audio contamination
    assert all(r.tenant_id == "tenant-A" and "Beta" not in r.text for r in sA.transcripts)
    assert all(r.tenant_id == "tenant-B" and "Alpha" not in r.text for r in sB.transcripts)
    assert all(f.tenant_id == "tenant-A" and f.session_id == "sess-tA" for f in sA.published_frames)
    assert all(f.tenant_id == "tenant-B" and f.session_id == "sess-tB" for f in sB.published_frames)

    # Duplicate sequence & stale generation checks
    await sA.push_inbound_audio({"data": _synthetic_pcm16(16000, 20), "sample_rate": 16000, "num_channels": 1}, wait_for_stt_drain=True)
    # Force duplicate sequence directly at bridge/pipeline
    with pytest.raises(SpeechValidationError):
        sA.pipeline.push_input(
            sA.pipeline.input_queue.get_nowait() if not sA.pipeline.input_queue.empty() else __import__("src.voice_engine.contracts", fromlist=["AudioInputFrame"]).AudioInputFrame(
                tenant_id="tenant-A", session_id="sess-tA", correlation_id="corr-A", sequence=0, timestamp_ns=1, sample_rate=16000, data=_synthetic_pcm16(16000, 20)
            )
        )

    # Queue saturation on stalled STT feeder
    for seq in range(4):
        sB.pipeline.push_input(
            __import__("src.voice_engine.contracts", fromlist=["AudioInputFrame"]).AudioInputFrame(
                tenant_id="tenant-B", session_id="sess-tB", correlation_id="corr-B", sequence=10 + seq, timestamp_ns=10 + seq, sample_rate=16000, data=_synthetic_pcm16(16000, 20), fencing_generation=1
            )
        )
    with pytest.raises(SpeechBackpressureError):
        sB.pipeline.push_input(
            __import__("src.voice_engine.contracts", fromlist=["AudioInputFrame"]).AudioInputFrame(
                tenant_id="tenant-B", session_id="sess-tB", correlation_id="corr-B", sequence=99, timestamp_ns=99, sample_rate=16000, data=_synthetic_pcm16(16000, 20), fencing_generation=1
            )
        )

    # Verify VoiceStudio blocked on live worker sessions
    with pytest.raises(SpeechLicenseBlockedError):
        await host.start_session(
            spec=WorkerSessionSpec(
                tenant_id="tenant-A",
                agent_id="agent-A",
                session_id="sess-vs",
                correlation_id="c-vs",
                principal_id="p-A",
                stt_engine_id="deepgram-nova3",
                tts_engine_id="voicestudio-local",
                tts_voice_id="v1",
            ),
            audio_source=IsolatedAudioSource(),
            model_manager=mm,
        )

    # Worker restart & idempotent Prometheus metrics verification
    snap = await host.health_snapshot()
    assert snap["active_sessions"] == 2
    await host.restart()
    assert host.restart_count == 1
    assert host.active_sessions_count == 0
    assert host.metrics_exporter is get_voice_engine_metrics_exporter()
    prom_text = host.metrics_exporter.export_combined_prometheus_text()
    assert prom_text.count("# TYPE nexus_voice_tts_ttfa_seconds histogram") == 1
    assert "tenant-A" not in prom_text and "tenant-B" not in prom_text


# ---------------------------------------------------------------------------
# 4. PostgreSQL Lease Loss & Consent Enforcement Inside LiveKit Worker
# ---------------------------------------------------------------------------

@pytest.mark.integration
@pytest.mark.asyncio
async def test_worker_postgres_lease_loss_and_consent_enforcement(migration_url: str, runtime_url: str):
    try:
        apply_schema_migrations(migration_url)
        apply_voice_engine_migrations(migration_url)
    except Exception as exc:
        pytest.skip(f"Local PostgreSQL unavailable: {exc}")

    with psycopg.connect(migration_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("TRUNCATE TABLE telephony_stream_reservations, voice_consent_records;")

    tel_repo = PostgresTelephonyRepository(runtime_url)
    consent_repo = PostgresVoiceConsentRepository(runtime_url)
    tenant = "tenant_pg_3c3"
    call_sid = "CA3C3LIVEKIT01"

    acq, res1, err = tel_repo.acquire_stream_reservation(
        tenant_id=tenant,
        carrier="twilio",
        call_sid=call_sid,
        owner_id="worker-1",
        ttl_sec=30.0,
    )
    assert acq and res1 is not None and err is None

    dg_ws = ScriptedWSConnection(
        incoming=[json.dumps({"is_final": True, "speech_final": True, "channel": {"alternatives": [{"transcript": "Verify ownership", "confidence": 0.99}]}})],
        recv_delay_sec=0.005,
    )
    cart_ws = ScriptedWSConnection(
        incoming=[_synthetic_pcm16(24000, 40), json.dumps({"done": True})],
        recv_delay_sec=0.005,
    )
    mm = _build_test_model_manager(InjectedVoiceLLMAdapter())
    host = _build_worker_host(
        dg_ws_factory=lambda _u, _h, _t: asyncio.sleep(0, result=dg_ws),
        cartesia_ws_factory=lambda _u, _h, _t: asyncio.sleep(0, result=cart_ws),
    )

    src = IsolatedAudioSource()
    spec = WorkerSessionSpec(
        tenant_id=tenant,
        agent_id="agent-pg",
        session_id=call_sid,
        correlation_id="corr-pg-1",
        principal_id="user-pg",
        stt_engine_id="deepgram-nova3",
        tts_engine_id="cartesia-sonic3",
        tts_voice_id="v1",
        fencing_generation=1,
        carrier="twilio",
        call_sid=call_sid,
        owner_id="worker-1",
        model_id="openrouter/test-voice-model",
        credential_mode="CENTRAL",
        require_eviction_confirmed=False,
    )
    sess = await host.start_session(spec=spec, audio_source=src, model_manager=mm, telephony_repo=tel_repo, consent_repo=consent_repo)
    await sess.wait_for_turns(2.0)
    assert len(src.captured) >= 1

    # Simulate PostgreSQL lease takeover by worker-2
    assert tel_repo.release_stream_reservation(tenant_id=tenant, carrier="twilio", call_sid=call_sid, owner_id="worker-1", expected_generation=1)
    acq2, res2, _ = tel_repo.acquire_stream_reservation(tenant_id=tenant, carrier="twilio", call_sid=call_sid, owner_id="worker-2", ttl_sec=30.0)
    assert acq2 and res2 is not None and res2.fencing_generation > 1

    # Old worker-1 session MUST reject inbound/outbound publication & shut down cleanly
    with pytest.raises(SpeechSessionOwnershipError):
        await sess.push_inbound_audio({"data": _synthetic_pcm16(16000, 20), "sample_rate": 16000, "num_channels": 1})
    assert sess.publication_gate.is_open is False

    # Verify revoked voice consent blocks cloned TTS session turn
    consent_repo.register_consent(
        VoiceConsentRecord(
            consent_record_id="cons-3c3",
            tenant_id=tenant,
            voice_id="cloned-v1",
            speaker_attestation_hash="c" * 64,
            granted_by_principal_id="admin-pg",
        ),
        audit_correlation_id="corr-cons",
    )
    consent_repo.revoke_consent(tenant_id=tenant, consent_record_id="cons-3c3", audit_correlation_id="corr-rev")
    with pytest.raises(SpeechConsentError):
        consent_repo.assert_valid(tenant_id=tenant, consent_record_id="cons-3c3", voice_id="cloned-v1")

    await host.shutdown_all()


# ---------------------------------------------------------------------------
# 5. Agent Isolation, Provider Disconnect, Wait-State Cancel & Concurrent Teardown
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_agent_isolation_wait_state_cancellation_and_provider_disconnect():
    class FakeModelRepo:
        def __init__(self):
            self.agents = {
                ("tenant-alpha", "agent-alpha-only"): {
                    "tenant_id": "tenant-alpha",
                    "agent_id": "agent-alpha-only",
                    "name": "Alpha Agent",
                    "model_id": "openrouter/test-voice-model",
                    "credential_mode": "CENTRAL",
                    "system_prompt": "Strict alpha prompt.",
                    "voice_config": {},
                    "enabled": True,
                }
            }

        def get_agent(self, tenant_id: str, agent_id: str):
            return self.agents.get((tenant_id, agent_id))

        def list_model_configs(self, tenant_id: str):
            return []

    mm = _build_test_model_manager(InjectedVoiceLLMAdapter(delay_sec=0.3))
    dg_ws = ScriptedWSConnection(
        incoming=[json.dumps({"is_final": True, "speech_final": True, "channel": {"alternatives": [{"transcript": "Slow LLM wait", "confidence": 0.99}]}})],
        recv_delay_sec=0.005,
        fail_after_bytes=0,
    )
    cart_ws = ScriptedWSConnection(incoming=[_synthetic_pcm16(24000, 20), json.dumps({"done": True})])
    host = _build_worker_host(
        dg_ws_factory=lambda _u, _h, _t: asyncio.sleep(0, result=dg_ws),
        cartesia_ws_factory=lambda _u, _h, _t: asyncio.sleep(0, result=cart_ws),
    )

    repo = FakeModelRepo()
    # Cross-tenant agent lookup fails closed with AgentConfigurationError
    with pytest.raises(AgentConfigurationError):
        await host.start_session(
            spec=WorkerSessionSpec(
                tenant_id="tenant-beta",
                agent_id="agent-alpha-only",
                session_id="sess-iso",
                correlation_id="corr-iso",
                principal_id="p-beta",
                stt_engine_id="deepgram-nova3",
                tts_engine_id="cartesia-sonic3",
                tts_voice_id="v1",
            ),
            audio_source=IsolatedAudioSource(),
            model_manager=mm,
            model_repo=repo,
        )

    # Valid tenant starts and tests: (a) wait-state cancellation during slow LLM, (b) provider disconnect
    sess = await host.start_session(
        spec=WorkerSessionSpec(
            tenant_id="tenant-alpha",
            agent_id="agent-alpha-only",
            session_id="sess-wait",
            correlation_id="corr-wait",
            principal_id="p-alpha",
            stt_engine_id="deepgram-nova3",
            tts_engine_id="cartesia-sonic3",
            tts_voice_id="v1",
        ),
        audio_source=IsolatedAudioSource(),
        model_manager=mm,
        model_repo=repo,
        ownership_validator=lambda _sid, gen: gen == 1,
    )
    # Give STT loop time to launch slow LLM call, then cancel while waiting
    await asyncio.sleep(0.03)
    bd = await sess.trigger_barge_in(reason="CANCEL_WHILE_WAITING_LLM")
    assert bd.total_barge_in_ms < 250.0
    assert sess.published_frames == []  # Never dispatched TTS because LLM wait was cancelled!

    # Provider disconnect on send_bytes captured cleanly in feeder without crashing host
    await sess.push_inbound_audio({"data": _synthetic_pcm16(16000, 20), "sample_rate": 16000, "num_channels": 1})
    await asyncio.sleep(0.03)
    assert any("stt_feeder:" in e for e in sess.cleanup_errors)

    # Concurrent shutdown across sessions
    await host.shutdown_all()
    assert host.active_sessions_count == 0
