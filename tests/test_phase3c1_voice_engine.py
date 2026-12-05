"""
Phase 3C.1 Real-Time Voice Engine Foundation: Isolated Verification Suite.

Uses ONLY synthetic PCM audio frames and explicitly flagged mock engines
(`is_mock=True`, `allow_explicit_test_mock=True` in `internal_rd` test mode).
Zero live API calls, zero model downloads, zero VoiceStudio installation.
"""

from __future__ import annotations

import asyncio
import math
import struct
import time
from typing import AsyncIterator, Dict, List, Optional

import pytest
from pydantic import ValidationError

from src.voice_engine.contracts import (
    AudioEncoding,
    AudioInputFrame,
    CancellationContext,
    EngineOperation,
    LicenseStatus,
    SessionLifecycleState,
    SpeechEngineCapabilities,
    SpeechEngineHealth,
    SpeechGenerationChunk,
    SpeechGenerationRequest,
    SpeechRecognitionResult,
    SpeechUsageMetrics,
    VoiceConsentRecord,
    VoiceEngineConfig,
    VoiceSessionContext,
)
from src.voice_engine.interfaces import (
    SpeechBackpressureError,
    SpeechConsentError,
    SpeechEngineRegistry,
    SpeechLicenseBlockedError,
    SpeechMockProhibitedError,
    SpeechProviderFailureError,
    SpeechSessionOwnershipError,
    SpeechTimeoutError,
    SpeechUnauthorizedError,
    StreamingSTTEngine,
    StreamingTTSEngine,
)
from src.voice_engine.observability import (
    VoiceObservabilityCollector,
    redact_transcript_for_telemetry,
    safe_voice_log_payload,
)
from src.voice_engine.session_manager import (
    NexusVoiceRuntime,
    VoiceConsentRegistry,
    VoiceSessionManager,
)
from src.voice_engine.voicestudio_adapter import (
    VoiceStudioAdapterConfig,
    VoiceStudioCompatibilityAdapter,
    VoiceStudioOperation,
)


def _make_synthetic_pcm16(sample_rate: int = 16000, duration_ms: int = 20, freq_hz: float = 440.0) -> bytes:
    """Generates a pure synthetic sine-wave PCM16 mono frame (never real user speech)."""
    num_samples = (sample_rate * duration_ms) // 1000
    buf = bytearray(num_samples * 2)
    for i in range(num_samples):
        sample = int(8000 * math.sin(2.0 * math.pi * freq_hz * (i / sample_rate)))
        struct.pack_into("<h", buf, i * 2, sample)
    return bytes(buf)


class ExplicitMockStreamingSTT(StreamingSTTEngine):
    """Explicitly labeled synthetic/mock STT engine for Phase 3C.1 unit tests."""

    def __init__(self, *, engine_id: str = "explicit-mock-stt", delay_sec: float = 0.0, transcript: str = "hello world") -> None:
        self._engine_id = engine_id
        self._delay_sec = delay_sec
        self._transcript = transcript
        self.received_frames: List[AudioInputFrame] = []
        self.closed_sessions: List[str] = []

    def capabilities(self) -> SpeechEngineCapabilities:
        return SpeechEngineCapabilities(
            engine_id=self._engine_id,
            provider_name="explicit_test_mock_stt",
            is_mock=True,
            supported_operations=(EngineOperation.STREAMING_STT,),
            native_sample_rate=16000,
            supported_sample_rates=(8000, 16000),
            supports_true_token_streaming=True,
            supports_mid_stream_cancel=True,
            max_concurrent_streams=8,
            license_status=LicenseStatus.CLEARED_FOR_INTERNAL_R_AND_D,
        )

    async def health(self) -> SpeechEngineHealth:
        return SpeechEngineHealth(
            engine_id=self._engine_id,
            healthy=True,
            max_concurrent_streams=8,
            license_cleared_for_env=True,
        )

    async def open_stream(self, session: VoiceSessionContext, cancellation: CancellationContext) -> None:
        return None

    async def push_frame(self, frame: AudioInputFrame, cancellation: CancellationContext) -> None:
        self.received_frames.append(frame)

    async def stream_results(
        self,
        session: VoiceSessionContext,
        cancellation: CancellationContext,
    ) -> AsyncIterator[SpeechRecognitionResult]:
        if self._delay_sec > 0:
            await asyncio.sleep(self._delay_sec)
        if cancellation.is_cancelled:
            return
        yield SpeechRecognitionResult(
            tenant_id=session.tenant_id,
            session_id=session.session_id,
            correlation_id=session.correlation_id,
            engine_id=self._engine_id,
            sequence=0,
            timestamp_ns=time.time_ns(),
            text=self._transcript,
            is_final=True,
            end_of_turn=True,
            confidence=0.99,
            processing_latency_ms=4.5,
        )

    async def close_stream(self, session: VoiceSessionContext) -> None:
        self.closed_sessions.append(session.session_id)


class ExplicitMockStreamingTTS(StreamingTTSEngine):
    """Explicitly labeled synthetic/mock TTS engine for Phase 3C.1 unit tests."""

    def __init__(
        self,
        *,
        engine_id: str = "explicit-mock-tts",
        chunks_count: int = 3,
        chunk_delay_sec: float = 0.005,
        fail_with_error: Optional[str] = None,
        stall_sec: float = 0.0,
    ) -> None:
        self._engine_id = engine_id
        self._chunks_count = chunks_count
        self._chunk_delay_sec = chunk_delay_sec
        self._fail_with_error = fail_with_error
        self._stall_sec = stall_sec

    def capabilities(self) -> SpeechEngineCapabilities:
        return SpeechEngineCapabilities(
            engine_id=self._engine_id,
            provider_name="explicit_test_mock_tts",
            is_mock=True,
            supported_operations=(EngineOperation.STREAMING_TTS,),
            native_sample_rate=24000,
            supported_sample_rates=(16000, 24000),
            supports_true_token_streaming=True,
            supports_mid_stream_cancel=True,
            max_concurrent_streams=8,
            license_status=LicenseStatus.CLEARED_FOR_INTERNAL_R_AND_D,
        )

    async def health(self) -> SpeechEngineHealth:
        return SpeechEngineHealth(
            engine_id=self._engine_id,
            healthy=self._fail_with_error is None,
            max_concurrent_streams=8,
            license_cleared_for_env=True,
        )

    async def synthesize_stream(
        self,
        request: SpeechGenerationRequest,
        session: VoiceSessionContext,
        cancellation: CancellationContext,
    ) -> AsyncIterator[SpeechGenerationChunk]:
        if self._stall_sec > 0:
            await asyncio.sleep(self._stall_sec)
        if self._fail_with_error:
            yield SpeechGenerationChunk(
                tenant_id=session.tenant_id,
                session_id=session.session_id,
                correlation_id=session.correlation_id,
                utterance_id=request.utterance_id,
                engine_id=self._engine_id,
                sequence=0,
                timestamp_ns=time.time_ns(),
                audio_bytes=b"",
                sample_rate=request.target_sample_rate,
                is_final=True,
                error_code=self._fail_with_error,
            )
            return

        pcm = _make_synthetic_pcm16(sample_rate=request.target_sample_rate, duration_ms=20)
        for seq in range(self._chunks_count):
            if cancellation.is_cancelled:
                break
            await asyncio.sleep(self._chunk_delay_sec)
            if cancellation.is_cancelled:
                break
            yield SpeechGenerationChunk(
                tenant_id=session.tenant_id,
                session_id=session.session_id,
                correlation_id=session.correlation_id,
                utterance_id=request.utterance_id,
                engine_id=self._engine_id,
                sequence=seq,
                timestamp_ns=time.time_ns(),
                audio_bytes=pcm,
                sample_rate=request.target_sample_rate,
                channels=1,
                encoding=AudioEncoding.PCM_S16LE,
                frame_duration_ms=20,
                is_final=(seq == self._chunks_count - 1),
                ttfa_ms=12.0 if seq == 0 else None,
                rtf=0.18 if seq == self._chunks_count - 1 else None,
            )

    async def close(self) -> None:
        return None


def _rd_config(**overrides) -> VoiceEngineConfig:
    defaults = dict(
        environment="internal_rd",
        commercial_mode=False,
        allow_explicit_test_mock=True,
        voicestudio_adapter_enabled=False,
        max_concurrent_sessions_global=4,
        max_concurrent_sessions_per_tenant=2,
        max_input_queue_frames=8,
        max_output_queue_frames=8,
        stt_timeout_ms=500,
        tts_timeout_ms=500,
    )
    defaults.update(overrides)
    return VoiceEngineConfig(**defaults)


def _make_session_ctx(
    tenant_id: str = "tenant-alpha",
    session_id: str = "sess-1",
    fencing_generation: int = 1,
    sample_rate: int = 16000,
) -> VoiceSessionContext:
    return VoiceSessionContext(
        tenant_id=tenant_id,
        agent_id="agent-01",
        session_id=session_id,
        correlation_id=f"corr-{session_id}",
        principal_id="user-1",
        fencing_generation=fencing_generation,
        sample_rate=sample_rate,
        max_input_queue_frames=4,
        max_output_queue_frames=4,
    )


# ---------------------------------------------------------------------------
# 1 & 2. Audio Contract, Sample-Rate, and Encoding Validation
# ---------------------------------------------------------------------------

def test_audio_contract_and_sample_rate_encoding_validation():
    valid_pcm = _make_synthetic_pcm16(sample_rate=16000, duration_ms=20)
    frame = AudioInputFrame(
        tenant_id="tenant-a",
        session_id="sess-1",
        correlation_id="corr-1",
        sequence=0,
        timestamp_ns=1000,
        sample_rate=16000,
        channels=1,
        encoding=AudioEncoding.PCM_S16LE,
        frame_duration_ms=20,
        data=valid_pcm,
    )
    assert len(frame.data) == 640

    # Unsupported PCM sample rate (22050 Hz rejected)
    with pytest.raises(ValidationError):
        AudioInputFrame(
            tenant_id="tenant-a",
            session_id="sess-1",
            correlation_id="corr-1",
            sequence=1,
            timestamp_ns=2000,
            sample_rate=22050,
            channels=1,
            encoding=AudioEncoding.PCM_S16LE,
            frame_duration_ms=20,
            data=valid_pcm,
        )

    # Misaligned odd byte count or wrong sample count for frame_duration_ms rejected
    with pytest.raises(ValidationError):
        AudioInputFrame(
            tenant_id="tenant-a",
            session_id="sess-1",
            correlation_id="corr-1",
            sequence=1,
            timestamp_ns=2000,
            sample_rate=16000,
            channels=1,
            encoding=AudioEncoding.PCM_S16LE,
            frame_duration_ms=20,
            data=valid_pcm[:-1],
        )

    # G.711 mu-law only permitted at 8000 Hz mono
    with pytest.raises(ValidationError):
        AudioInputFrame(
            tenant_id="tenant-a",
            session_id="sess-1",
            correlation_id="corr-1",
            sequence=1,
            timestamp_ns=2000,
            sample_rate=16000,
            channels=1,
            encoding=AudioEncoding.MULAW,
            frame_duration_ms=20,
            data=b"\xff" * 160,
        )

    # Process-local ownership authority rejected on VoiceSessionContext
    with pytest.raises(ValidationError):
        VoiceSessionContext(
            tenant_id="tenant-a",
            agent_id="agent-1",
            session_id="sess-x",
            correlation_id="corr-x",
            principal_id="p-1",
            fencing_generation=1,
            ownership_authority="process_local_only",
        )


# ---------------------------------------------------------------------------
# 3 & 4. Session Ownership & Tenant Isolation
# ---------------------------------------------------------------------------

def test_session_ownership_and_tenant_isolation():
    generations: Dict[str, int] = {"sess-1": 2}
    mgr = VoiceSessionManager(
        _rd_config(),
        ownership_validator=lambda sid, gen: generations.get(sid) == gen,
    )

    # Stale generation rejected on create
    stale_ctx = _make_session_ctx(tenant_id="tenant-alpha", session_id="sess-1", fencing_generation=1)
    with pytest.raises(SpeechSessionOwnershipError):
        mgr.create_session(stale_ctx)

    # Active owner succeeds
    active_ctx = _make_session_ctx(tenant_id="tenant-alpha", session_id="sess-1", fencing_generation=2)
    mgr.create_session(active_ctx)
    mgr.transition(tenant_id="tenant-alpha", session_id="sess-1", new_state=SessionLifecycleState.ACTIVE)

    # Another tenant cannot access sess-1
    with pytest.raises(SpeechUnauthorizedError):
        mgr.get_session(tenant_id="tenant-beta", session_id="sess-1")

    # Another tenant cannot push frames into sess-1
    pcm = _make_synthetic_pcm16(16000, 20)
    with pytest.raises(SpeechUnauthorizedError):
        mgr.enqueue_input_frame(
            AudioInputFrame(
                tenant_id="tenant-beta",
                session_id="sess-1",
                correlation_id="corr-evil",
                sequence=0,
                timestamp_ns=100,
                sample_rate=16000,
                data=pcm,
            )
        )

    # Simulate takeover to generation 3: original generation 2 is now fenced out
    generations["sess-1"] = 3
    with pytest.raises(SpeechSessionOwnershipError):
        mgr.get_session(tenant_id="tenant-alpha", session_id="sess-1")


# ---------------------------------------------------------------------------
# 5. Cancellation Propagation & Barge-In
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cancellation_propagation_and_barge_in():
    parent = CancellationContext(correlation_id="corr-root")
    child = CancellationContext(correlation_id="corr-child", parent=parent)
    parent.cancel(reason="CALL_ENDED", requested_by="test")
    assert parent.is_cancelled is True
    assert child.is_cancelled is True
    assert child.reason == "CALL_ENDED"

    cfg = _rd_config()
    reg = SpeechEngineRegistry(cfg)
    stt = ExplicitMockStreamingSTT(delay_sec=0.0, transcript="interrupt me")
    tts = ExplicitMockStreamingTTS(chunks_count=20, chunk_delay_sec=0.03)
    reg.register_stt(stt)
    reg.register_tts(tts)

    mgr = VoiceSessionManager(cfg)
    rt = NexusVoiceRuntime(config=cfg, registry=reg, session_manager=mgr)
    ctx = _make_session_ctx(sample_rate=24000)
    await rt.start_session(ctx, stt_engine_id="explicit-mock-stt")

    async def slow_llm(_ctx: VoiceSessionContext, text: str, _cancel: CancellationContext) -> str:
        return "One two three four five six seven eight"

    turn_task = asyncio.create_task(
        rt.run_turn(
            session=ctx,
            stt_engine_id="explicit-mock-stt",
            tts_engine_id="explicit-mock-tts",
            tts_voice_id="voice-1",
            llm_callback=slow_llm,
        )
    )
    await asyncio.sleep(0.05)
    barge_ms = await rt.trigger_barge_in(tenant_id=ctx.tenant_id, session_id=ctx.session_id)
    frames, metrics = await turn_task
    assert barge_ms is not None and barge_ms < 250.0
    assert len(frames) < 20
    assert metrics.cancellation_latency_ms is not None


# ---------------------------------------------------------------------------
# 6. Queue Limits & Backpressure
# ---------------------------------------------------------------------------

def test_bounded_queues_and_concurrency_backpressure():
    mgr = VoiceSessionManager(_rd_config(max_concurrent_sessions_global=2, max_concurrent_sessions_per_tenant=1))
    s1 = _make_session_ctx(tenant_id="tenant-a", session_id="s1")
    mgr.create_session(s1)

    # Same tenant hits per-tenant concurrency cap
    with pytest.raises(SpeechBackpressureError):
        mgr.create_session(_make_session_ctx(tenant_id="tenant-a", session_id="s2"))

    # Tenant b hits global cap on third attempt
    mgr.create_session(_make_session_ctx(tenant_id="tenant-b", session_id="s3"))
    with pytest.raises(SpeechBackpressureError):
        mgr.create_session(_make_session_ctx(tenant_id="tenant-c", session_id="s4"))

    # Fill input queue to max_input_queue_frames=4, then expect backpressure
    pcm = _make_synthetic_pcm16(16000, 20)
    for seq in range(4):
        mgr.enqueue_input_frame(
            AudioInputFrame(
                tenant_id="tenant-a",
                session_id="s1",
                correlation_id="corr-s1",
                sequence=seq,
                timestamp_ns=1000 + seq,
                sample_rate=16000,
                data=pcm,
            )
        )
    with pytest.raises(SpeechBackpressureError):
        mgr.enqueue_input_frame(
            AudioInputFrame(
                tenant_id="tenant-a",
                session_id="s1",
                correlation_id="corr-s1",
                sequence=4,
                timestamp_ns=1004,
                sample_rate=16000,
                data=pcm,
            )
        )


# ---------------------------------------------------------------------------
# 7 & 8. Timeout Behavior & Provider Failure
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_timeout_and_provider_failure_fail_closed():
    cfg = _rd_config(stt_timeout_ms=100, tts_timeout_ms=100)
    reg = SpeechEngineRegistry(cfg)
    stt = ExplicitMockStreamingSTT(delay_sec=0.0, transcript="hi")
    tts_stall = ExplicitMockStreamingTTS(engine_id="stall-tts", stall_sec=0.4)
    tts_err = ExplicitMockStreamingTTS(engine_id="err-tts", fail_with_error="UPSTREAM_502")
    reg.register_stt(stt)
    reg.register_tts(tts_stall)
    reg.register_tts(tts_err)

    mgr = VoiceSessionManager(cfg)
    rt = NexusVoiceRuntime(config=cfg, registry=reg, session_manager=mgr)
    ctx = _make_session_ctx()
    await rt.start_session(ctx, stt_engine_id="explicit-mock-stt")

    async def llm_ok(_c, _t, _tok) -> str:
        return "response text"

    with pytest.raises(SpeechTimeoutError):
        await rt.run_turn(
            session=ctx,
            stt_engine_id="explicit-mock-stt",
            tts_engine_id="stall-tts",
            tts_voice_id="v1",
            llm_callback=llm_ok,
        )

    with pytest.raises(SpeechProviderFailureError):
        await rt.run_turn(
            session=ctx,
            stt_engine_id="explicit-mock-stt",
            tts_engine_id="err-tts",
            tts_voice_id="v1",
            llm_callback=llm_ok,
        )


# ---------------------------------------------------------------------------
# 9. No Silent Mock Fallback & Commercial License Blocking
# ---------------------------------------------------------------------------

def test_no_silent_mock_fallback_and_commercial_gate():
    # Mock prohibited when allow_explicit_test_mock=False
    strict_cfg = _rd_config(allow_explicit_test_mock=False)
    strict_reg = SpeechEngineRegistry(strict_cfg)
    with pytest.raises(SpeechMockProhibitedError):
        strict_reg.register_tts(ExplicitMockStreamingTTS())

    # Unknown engine fails closed (never falls back to mock or alternate provider)
    rd_cfg = _rd_config(allow_explicit_test_mock=True)
    rd_reg = SpeechEngineRegistry(rd_cfg)
    rd_reg.register_tts(ExplicitMockStreamingTTS())
    with pytest.raises(SpeechProviderFailureError):
        rd_reg.get_tts("nonexistent-provider")

    # allow_fallback=True rejected right on SpeechGenerationRequest contract
    with pytest.raises(ValidationError):
        SpeechGenerationRequest(
            tenant_id="tenant-a",
            agent_id="agent-1",
            session_id="s1",
            correlation_id="c1",
            utterance_id="u1",
            text="hello",
            engine_id="explicit-mock-tts",
            voice_id="v1",
            allow_fallback=True,
        )

    # Commercial mode rejects mocks and non-cleared licenses
    with pytest.raises(ValidationError):
        VoiceEngineConfig(environment="production", commercial_mode=True, allow_explicit_test_mock=True)


# ---------------------------------------------------------------------------
# 10 & 11. Credential Redaction & Transcript PII Redaction
# ---------------------------------------------------------------------------

def test_credential_and_transcript_pii_redaction():
    raw_transcript = "Call me at alice@example.com or use SSN 123-45-6789"
    redacted, digest, cats = redact_transcript_for_telemetry(raw_transcript)
    assert "alice@example.com" not in redacted
    assert "123-45-6789" not in redacted
    assert "EMAIL" in cats and "US_SSN" in cats
    assert len(digest) == 16

    safe_log = safe_voice_log_payload(
        {
            "authorization": "Bearer sk-secret-token-1234567890abcdef",
            "api_key": "super_secret_key_value",
            "db_dsn": "postgresql://nexus:SuperPass@localhost:5433/nexus",
            "audio_bytes": b"\x01\x02\x03\x04",
            "transcript": raw_transcript,
        }
    )
    rendered = repr(safe_log)
    assert "sk-secret-token" not in rendered
    assert "super_secret_key_value" not in rendered
    assert "SuperPass" not in rendered
    assert "alice@example.com" not in rendered
    assert "123-45-6789" not in rendered
    assert "[REDACTED_AUDIO_BYTES:4]" in rendered


# ---------------------------------------------------------------------------
# 12. Voice Consent Enforcement
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_voice_consent_enforcement_and_revocation():
    cfg = _rd_config()
    reg = SpeechEngineRegistry(cfg)
    reg.register_stt(ExplicitMockStreamingSTT())
    reg.register_tts(ExplicitMockStreamingTTS())
    mgr = VoiceSessionManager(cfg)
    rt = NexusVoiceRuntime(config=cfg, registry=reg, session_manager=mgr)

    ctx = _make_session_ctx()
    await rt.start_session(ctx, stt_engine_id="explicit-mock-stt")

    # Missing consent record blocks cloned voice
    with pytest.raises(SpeechConsentError):
        await rt.run_turn(
            session=ctx,
            stt_engine_id="explicit-mock-stt",
            tts_engine_id="explicit-mock-tts",
            tts_voice_id="cloned-v1",
            llm_callback=lambda _c, _t, _tok: asyncio.sleep(0, result="ok"),
            is_cloned_voice=True,
            consent_record_id="missing-id",
        )

    # Register valid consent for tenant-alpha / cloned-v1
    mgr.consent_registry.register_consent(
        VoiceConsentRecord(
            consent_record_id="cons-1",
            tenant_id="tenant-alpha",
            voice_id="cloned-v1",
            speaker_attestation_hash="a" * 32,
            granted_by_principal_id="admin-1",
        )
    )
    # Cross-tenant consent reuse must still fail
    with pytest.raises(SpeechConsentError):
        mgr.consent_registry.assert_valid(
            tenant_id="tenant-beta",
            consent_record_id="cons-1",
            voice_id="cloned-v1",
        )

    # Revoking consent blocks subsequent cloned TTS
    mgr.consent_registry.revoke_consent(tenant_id="tenant-alpha", consent_record_id="cons-1")
    with pytest.raises(SpeechConsentError):
        await rt.run_turn(
            session=ctx,
            stt_engine_id="explicit-mock-stt",
            tts_engine_id="explicit-mock-tts",
            tts_voice_id="cloned-v1",
            llm_callback=lambda _c, _t, _tok: asyncio.sleep(0, result="ok"),
            is_cloned_voice=True,
            consent_record_id="cons-1",
        )


# ---------------------------------------------------------------------------
# 13. Metrics Correctness
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_metrics_percentiles_and_turn_pipeline():
    cfg = _rd_config()
    reg = SpeechEngineRegistry(cfg)
    reg.register_stt(ExplicitMockStreamingSTT(transcript="Check status"))
    reg.register_tts(ExplicitMockStreamingTTS(chunks_count=3, chunk_delay_sec=0.002))

    obs = VoiceObservabilityCollector()
    mgr = VoiceSessionManager(cfg)
    rt = NexusVoiceRuntime(config=cfg, registry=reg, session_manager=mgr, observability=obs)
    ctx = _make_session_ctx()
    await rt.start_session(ctx, stt_engine_id="explicit-mock-stt")

    async def llm_cb(_ctx: VoiceSessionContext, text: str, _cancel: CancellationContext) -> str:
        assert text == "Check status"
        return "Synthetic turn output"

    frames, m1 = await rt.run_turn(
        session=ctx,
        stt_engine_id="explicit-mock-stt",
        tts_engine_id="explicit-mock-tts",
        tts_voice_id="std-voice",
        llm_callback=llm_cb,
    )
    assert len(frames) == 3
    assert m1.is_mock is True
    assert m1.ttfa_ms == 12.0
    assert m1.rtf == 0.18

    # Record additional samples to verify p50/p95/p99 math deterministically
    for ttfa in [100.0, 200.0, 300.0, 400.0, 500.0]:
        obs.record(
            SpeechUsageMetrics(
                tenant_id="tenant-alpha",
                agent_id="agent-01",
                session_id="sess-1",
                correlation_id="corr-x",
                operation=EngineOperation.STREAMING_TTS,
                engine_id="explicit-mock-tts",
                model_id="mock",
                is_mock=True,
                ttfa_ms=ttfa,
            )
        )
    summary = obs.summary()
    assert summary["ttfa_ms"].count == 6
    assert summary["ttfa_ms"].p50 == 200.0
    assert summary["ttfa_ms"].p95 == 500.0
    assert summary["ttfa_ms"].max_val == 500.0


# ---------------------------------------------------------------------------
# 14. VoiceStudio Isolation Adapter Tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_voicestudio_isolation_adapter_boundaries():
    # Direct loopback rejected when require_isolated_proxy=True
    with pytest.raises(ValidationError):
        VoiceStudioAdapterConfig(enabled=True, base_url="http://127.0.0.1:3900")

    # Disabled by default fails closed
    disabled_adapter = VoiceStudioCompatibilityAdapter(
        config=VoiceStudioAdapterConfig(enabled=False),
        api_key_provider=lambda: "k" * 40,
        transport_fn=None,
    )
    req = SpeechGenerationRequest(
        tenant_id="tenant-a",
        agent_id="agent-1",
        session_id="s1",
        correlation_id="c1",
        utterance_id="u1",
        text="offline synthesis",
        engine_id="voxcpm2",
        voice_id="voice-1",
        stream=False,
    )
    with pytest.raises(SpeechProviderFailureError):
        await disabled_adapter.generate_offline_speech(
            req, cancellation=CancellationContext(correlation_id="c1")
        )

    # Enabled isolated proxy config but RESTRICTED license still blocks execution
    restricted_cfg = VoiceStudioAdapterConfig(
        enabled=True,
        base_url="https://voicestudio-ns.internal:8443",
        commercial_license_status=LicenseStatus.RESTRICTED,
    )
    restricted_adapter = VoiceStudioCompatibilityAdapter(
        config=restricted_cfg,
        api_key_provider=lambda: "k" * 40,
        transport_fn=None,
    )
    with pytest.raises(SpeechLicenseBlockedError):
        await restricted_adapter.generate_offline_speech(
            req, cancellation=CancellationContext(correlation_id="c1")
        )

    # Cleared for internal R&D with isolated proxy & valid Bearer secret
    captured_calls: List[dict] = []

    async def fake_transport(method, url, headers, payload, timeout_s):
        captured_calls.append({"method": method, "url": url, "headers": headers, "payload": payload})
        return {"status_code": 200, "audio_id": "aud-1"}

    consent_reg = VoiceConsentRegistry()
    consent_reg.register_consent(
        VoiceConsentRecord(
            consent_record_id="cons-admin-1",
            tenant_id="tenant-a",
            voice_id="cloned-v1",
            speaker_attestation_hash="b" * 32,
            granted_by_principal_id="admin-1",
        )
    )
    rd_vs_cfg = VoiceStudioAdapterConfig(
        enabled=True,
        base_url="https://voicestudio-ns.internal:8443",
        commercial_license_status=LicenseStatus.CLEARED_FOR_INTERNAL_R_AND_D,
    )
    adapter = VoiceStudioCompatibilityAdapter(
        config=rd_vs_cfg,
        api_key_provider=lambda: "s" * 40,
        consent_registry=consent_reg,
        transport_fn=fake_transport,
    )

    # Live call still blocked
    with pytest.raises(SpeechLicenseBlockedError):
        await adapter.generate_offline_speech(
            req, cancellation=CancellationContext(correlation_id="c1"), is_live_call=True
        )

    # Ordinary agent blocked from admin voice cloning
    with pytest.raises(SpeechUnauthorizedError):
        await adapter.clone_voice_admin(
            tenant_id="tenant-a",
            voice_id="cloned-v1",
            reference_audio=b"RIFF....WAVE",
            consent_record_id="cons-admin-1",
            correlation_id="c1",
            is_admin_principal=False,
        )

    # Offline TTS succeeds with Bearer header only (never URL query params)
    res = await adapter.generate_offline_speech(
        req, cancellation=CancellationContext(correlation_id="c1"), is_admin_principal=False
    )
    assert res["status_code"] == 200
    assert captured_calls[0]["headers"]["Authorization"] == "Bearer " + ("s" * 40)
    assert "?" not in captured_calls[0]["url"]
