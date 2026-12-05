"""
Phase 3C.2 Unit Tests: Real Speech Engine Adapters, Bounded Pipeline, LiveKit Bridge,
Prometheus Exporter, Security Boundaries & Opt-In Benchmark Gate.

Uses ONLY injected WebSocket/AudioSource transports and synthetic PCM16/mu-law audio.
Zero live paid API calls, zero model downloads, zero Phase 3B edits.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import struct
import time
from typing import Any, Dict, List, Optional

import pytest
from pydantic import ValidationError

from src.core.egress_gate import MediaEgressGate
from src.voice_engine.audio_streaming import AudioStreamingPipeline
from src.voice_engine.benchmark_runner import (
    is_real_provider_benchmark_enabled,
    run_tts_qualification_benchmark,
)
from src.voice_engine.cartesia_adapter import CartesiaStreamingTTS
from src.voice_engine.contracts import (
    AudioEncoding,
    AudioInputFrame,
    AudioOutputFrame,
    CancellationContext,
    EngineOperation,
    LicenseStatus,
    SpeechGenerationRequest,
    SpeechUsageMetrics,
    VoiceEngineConfig,
    VoiceSessionContext,
)
from src.voice_engine.deepgram_adapter import DeepgramStreamingSTT
from src.voice_engine.elevenlabs_adapter import ElevenLabsStreamingTTS
from src.voice_engine.interfaces import (
    SpeechBackpressureError,
    SpeechEngineRegistry,
    SpeechProviderFailureError,
    SpeechSessionOwnershipError,
    SpeechTimeoutError,
    SpeechUnauthorizedError,
    SpeechValidationError,
)
from src.voice_engine.livekit_bridge import LiveKitVoiceEngineBridge
from src.voice_engine.metrics_exporter import get_voice_engine_metrics_exporter
from src.voice_engine.provider_adapters import register_configured_speech_engines


def _pcm16_sine(sample_rate: int = 16000, duration_ms: int = 20) -> bytes:
    samples = (sample_rate * duration_ms) // 1000
    buf = bytearray(samples * 2)
    for i in range(samples):
        val = int(7000 * math.sin(2.0 * math.pi * 440.0 * (i / sample_rate)))
        struct.pack_into("<h", buf, i * 2, val)
    return bytes(buf)


def _session_ctx(
    *,
    tenant_id: str = "tenant-3c2",
    session_id: str = "sess-3c2",
    sample_rate: int = 24000,
    fencing_generation: int = 2,
) -> VoiceSessionContext:
    return VoiceSessionContext(
        tenant_id=tenant_id,
        agent_id="agent-3c2",
        session_id=session_id,
        correlation_id=f"corr-{session_id}",
        principal_id="principal-3c2",
        fencing_generation=fencing_generation,
        sample_rate=sample_rate,
    )


class FakeWebSocketConnection:
    """Async deterministic in-memory WebSocket transport for adapter unit tests."""

    def __init__(
        self,
        *,
        incoming: Optional[List[Any]] = None,
        recv_delay_sec: float = 0.0,
        stall_forever: bool = False,
        fail_send: Optional[Exception] = None,
    ) -> None:
        self._incoming: asyncio.Queue[Any] = asyncio.Queue()
        for item in incoming or []:
            self._incoming.put_nowait(item)
        self._recv_delay_sec = recv_delay_sec
        self._stall_forever = stall_forever
        self._fail_send = fail_send
        self.sent_text: List[str] = []
        self.sent_bytes: List[bytes] = []
        self.closed = False

    @property
    def is_open(self) -> bool:
        return not self.closed

    async def send_text(self, payload: str) -> None:
        if self._fail_send:
            raise self._fail_send
        self.sent_text.append(payload)

    async def send_bytes(self, payload: bytes) -> None:
        if self._fail_send:
            raise self._fail_send
        self.sent_bytes.append(payload)

    async def recv(self) -> Any:
        if self._stall_forever:
            await asyncio.sleep(60.0)
        if self._recv_delay_sec > 0:
            await asyncio.sleep(self._recv_delay_sec)
        if self.closed and self._incoming.empty():
            return None
        return await self._incoming.get()

    async def close(self) -> None:
        self.closed = True
        self._incoming.put_nowait(None)


class FakeLiveKitAudioSource:
    def __init__(self) -> None:
        self.captured: List[Any] = []
        self.clear_calls = 0
        self.closed = False

    async def capture_frame(self, frame: Any) -> None:
        self.captured.append(frame)

    def clear_queue(self) -> None:
        self.clear_calls += 1
        self.captured.clear()

    async def aclose(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# A1. Deepgram Streaming STT Tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_deepgram_streaming_stt_headers_redaction_and_cancel():
    captured_connect: Dict[str, Any] = {}
    ws = FakeWebSocketConnection(
        incoming=[
            json.dumps({
                "is_final": False,
                "speech_final": False,
                "channel": {"alternatives": [{"transcript": "my email is", "confidence": 0.8}]},
            }),
            json.dumps({
                "is_final": True,
                "speech_final": True,
                "channel": {"alternatives": [{"transcript": "my email is alice@example.com", "confidence": 0.98}]},
            }),
            None,
        ],
        recv_delay_sec=0.005,
    )

    async def connector(url: str, headers: Dict[str, str], _timeout: float):
        captured_connect["url"] = url
        captured_connect["headers"] = headers
        return ws

    stt = DeepgramStreamingSTT(api_key="dg-secret-key-xyz", sample_rate=16000, ws_connector=connector)
    ctx = _session_ctx(sample_rate=16000)
    cancel = CancellationContext(correlation_id=ctx.correlation_id)

    await stt.open_stream(ctx, cancel)
    assert captured_connect["headers"]["Authorization"] == "Token dg-secret-key-xyz"
    assert "dg-secret-key-xyz" not in captured_connect["url"]
    assert "encoding=linear16" in captured_connect["url"]

    pcm = _pcm16_sine(16000, 20)
    await stt.push_frame(
        AudioInputFrame(
            tenant_id=ctx.tenant_id,
            session_id=ctx.session_id,
            correlation_id=ctx.correlation_id,
            sequence=0,
            timestamp_ns=time.time_ns(),
            sample_rate=16000,
            data=pcm,
        ),
        cancel,
    )
    assert ws.sent_bytes == [pcm]

    results = []
    async for res in stt.stream_results(ctx, cancel):
        results.append(res)

    assert len(results) == 2
    assert results[0].is_final is False and results[0].sequence == 0
    assert results[1].is_final is True and results[1].end_of_turn is True
    assert "alice@example.com" not in results[1].text
    assert "[REDACTED_EMAIL]" in results[1].text

    await stt.close_stream(ctx)
    assert any("CloseStream" in t for t in ws.sent_text)


@pytest.mark.asyncio
async def test_deepgram_cancel_blocks_stale_callbacks_and_missing_creds():
    stt_no_key = DeepgramStreamingSTT(api_key="", sample_rate=16000)
    ctx = _session_ctx(sample_rate=16000)
    with pytest.raises(SpeechUnauthorizedError):
        await stt_no_key.open_stream(ctx, CancellationContext(correlation_id=ctx.correlation_id))

    ws = FakeWebSocketConnection(
        incoming=[
            json.dumps({
                "is_final": True,
                "speech_final": True,
                "channel": {"alternatives": [{"transcript": "stale result", "confidence": 0.9}]},
            })
        ],
        recv_delay_sec=0.05,
    )

    async def connector(_url, _hdr, _t):
        return ws

    stt = DeepgramStreamingSTT(api_key="dg-test", sample_rate=16000, ws_connector=connector)
    cancel = CancellationContext(correlation_id=ctx.correlation_id)
    await stt.open_stream(ctx, cancel)
    cancel.cancel(reason="BARGE_IN")

    yielded = []
    async for res in stt.stream_results(ctx, cancel):
        yielded.append(res)
    assert yielded == []
    assert ws.closed is True


# ---------------------------------------------------------------------------
# A2. Cartesia Streaming TTS Tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cartesia_incremental_streaming_ttfa_rtf_and_cancel():
    chunk_40ms = _pcm16_sine(24000, 40)
    captured_hdrs: Dict[str, str] = {}

    async def make_ws_with_context_echo():
        # Populates context_id wildcard or binary bytes (binary PCM chunks don't carry context_id)
        return FakeWebSocketConnection(
            incoming=[
                chunk_40ms,
                chunk_40ms,
                json.dumps({"done": True}),
            ],
            recv_delay_sec=0.005,
        )

    ws = await make_ws_with_context_echo()

    async def connector(url: str, headers: Dict[str, str], _timeout: float):
        captured_hdrs.update(headers)
        assert "X-API-Key" in headers
        assert "secret" not in url
        return ws

    tts = CartesiaStreamingTTS(api_key="cart-secret-123", ws_connector=connector)
    ctx = _session_ctx(sample_rate=24000)
    req = SpeechGenerationRequest(
        tenant_id=ctx.tenant_id,
        agent_id=ctx.agent_id,
        session_id=ctx.session_id,
        correlation_id=ctx.correlation_id,
        utterance_id="utt-cart-1",
        text="Streaming Cartesia test sentence.",
        engine_id="cartesia-sonic3",
        voice_id="voice-1",
        target_sample_rate=24000,
    )
    cancel = CancellationContext(correlation_id=ctx.correlation_id)
    chunks = []
    async for c in tts.synthesize_stream(req, ctx, cancel):
        chunks.append(c)

    # 80ms PCM16 sliced incrementally into 20ms frames -> 4 non-final + 1 final silent marker
    assert len(chunks) >= 4
    assert chunks[0].ttfa_ms is not None and chunks[0].ttfa_ms >= 0.0
    assert chunks[0].is_final is False
    assert chunks[-1].is_final is True and chunks[-1].rtf is not None
    assert captured_hdrs["X-API-Key"] == "cart-secret-123"

    # Test genuine mid-stream cancellation sends {"context_id": ..., "cancel": True}
    ws_stall = FakeWebSocketConnection(incoming=[chunk_40ms], stall_forever=True)
    # Wait: first chunk arrives only if incoming doesn't block immediately; simulate stall after first chunk:
    ws_cancel = FakeWebSocketConnection(incoming=[chunk_40ms], recv_delay_sec=0.05)

    async def connector_stall(_u, _h, _t):
        return ws_cancel

    tts_cancel = CartesiaStreamingTTS(api_key="cart-secret-123", ws_connector=connector_stall)
    cancel2 = CancellationContext(correlation_id=ctx.correlation_id)

    async def _trigger():
        await asyncio.sleep(0.02)
        cancel2.cancel(reason="USER_BARGE_IN")

    t = asyncio.create_task(_trigger())
    collected2 = []
    async for c in tts_cancel.synthesize_stream(req, ctx, cancel2):
        collected2.append(c)
    await t
    assert any('"cancel": true' in m for m in ws_cancel.sent_text)
    assert cancel2.cancellation_latency_ms() is not None


@pytest.mark.asyncio
async def test_cartesia_timeout_and_error_fail_closed():
    ws_stall = FakeWebSocketConnection(stall_forever=True)

    async def connector(_u, _h, _t):
        return ws_stall

    tts = CartesiaStreamingTTS(api_key="cart-key", ws_connector=connector)
    ctx = _session_ctx(sample_rate=24000)
    req = SpeechGenerationRequest(
        tenant_id=ctx.tenant_id,
        agent_id=ctx.agent_id,
        session_id=ctx.session_id,
        correlation_id=ctx.correlation_id,
        utterance_id="utt-timeout",
        text="Hello",
        engine_id="cartesia-sonic3",
        voice_id="v1",
        target_sample_rate=24000,
        timeout_ms=100,
    )
    with pytest.raises(SpeechTimeoutError):
        async for _ in tts.synthesize_stream(req, ctx, CancellationContext(correlation_id="c1")):
            pass


# ---------------------------------------------------------------------------
# A3. ElevenLabs Streaming TTS Tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_elevenlabs_explicit_pcm_negotiation_and_cancel_closes_socket():
    chunk_20ms = _pcm16_sine(24000, 20)
    b64_chunk = base64.b64encode(chunk_20ms).decode("ascii")
    captured_url: List[str] = []

    ws = FakeWebSocketConnection(
        incoming=[
            json.dumps({"audio": b64_chunk, "isFinal": False}),
            json.dumps({"audio": b64_chunk, "isFinal": True}),
        ],
        recv_delay_sec=0.005,
    )

    async def connector(url: str, headers: Dict[str, str], _t: float):
        captured_url.append(url)
        assert headers["xi-api-key"] == "el-key-xyz"
        return ws

    tts = ElevenLabsStreamingTTS(api_key="el-key-xyz", ws_connector=connector)
    ctx = _session_ctx(sample_rate=24000)
    req = SpeechGenerationRequest(
        tenant_id=ctx.tenant_id,
        agent_id=ctx.agent_id,
        session_id=ctx.session_id,
        correlation_id=ctx.correlation_id,
        utterance_id="utt-el-1",
        text="ElevenLabs test",
        engine_id="elevenlabs-turbo-v2_5",
        voice_id="voice-abc",
        target_sample_rate=24000,
    )
    chunks = []
    async for c in tts.synthesize_stream(req, ctx, CancellationContext(correlation_id="c1")):
        chunks.append(c)

    assert "output_format=pcm_24000" in captured_url[0]
    assert len(chunks) >= 2
    assert chunks[0].ttfa_ms is not None
    assert chunks[-1].is_final is True and chunks[-1].rtf is not None
    assert json.loads(ws.sent_text[0])["text"] == " "
    assert json.loads(ws.sent_text[-1])["text"] == ""

    # Unsupported 8000 Hz rejected explicitly by ElevenLabs adapter
    bad_req = req.model_copy(update={"target_sample_rate": 8000})
    with pytest.raises(SpeechValidationError):
        async for _ in tts.synthesize_stream(bad_req, ctx, CancellationContext(correlation_id="c2")):
            pass

    # Cancellation during mid-stream halts downstream delivery and closes WebSocket
    ws_cancel = FakeWebSocketConnection(
        incoming=[json.dumps({"audio": b64_chunk, "isFinal": False})],
        recv_delay_sec=0.04,
    )

    async def cancel_conn(_u, _h, _t):
        return ws_cancel

    tts_cancel = ElevenLabsStreamingTTS(api_key="el-key-xyz", ws_connector=cancel_conn)
    cancel_tok = CancellationContext(correlation_id="c3")

    async def _fire_cancel():
        await asyncio.sleep(0.015)
        cancel_tok.cancel(reason="BARGE_IN")

    task = asyncio.create_task(_fire_cancel())
    async for _ in tts_cancel.synthesize_stream(req, ctx, cancel_tok):
        pass
    await task
    assert ws_cancel.closed is True
    assert cancel_tok.cancellation_latency_ms() is not None


# ---------------------------------------------------------------------------
# A4. Registry Isolation & Zero Silent Fallback
# ---------------------------------------------------------------------------

def test_provider_registry_no_silent_fallback_or_default_mock():
    cfg = VoiceEngineConfig(environment="internal_rd", commercial_mode=False, allow_explicit_test_mock=False)
    reg = SpeechEngineRegistry(cfg)
    assert reg.config.commercial_mode is False
    # Nothing registered by default
    with pytest.raises(SpeechProviderFailureError):
        reg.get_tts("cartesia-sonic3")

    # Register real adapter explicitly; commercial mode rejects CLEARED_FOR_COMMERCIAL_REVIEW? Wait:
    # `CLEARED_FOR_COMMERCIAL_REVIEW` is allowed ONLY on explicit registration; unknown engine still fails closed.
    async def dummy_conn(_u, _h, _t):
        return FakeWebSocketConnection()

    cart = CartesiaStreamingTTS(api_key="k", ws_connector=dummy_conn)
    register_configured_speech_engines(reg, tts_engines=(cart,))
    assert reg.get_tts("cartesia-sonic3") is cart
    with pytest.raises(SpeechProviderFailureError):
        reg.get_tts("elevenlabs-turbo-v2_5")


# ---------------------------------------------------------------------------
# B & C. AudioStreamingPipeline + LiveKit Bridge + Fencing Tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_audio_streaming_pipeline_fencing_resampling_barge_in_and_timeouts():
    active_gen = {"sess-p": 3}
    pipe = AudioStreamingPipeline(
        tenant_id="tenant-a",
        session_id="sess-p",
        correlation_id="corr-p",
        fencing_generation=3,
        internal_sample_rate=16000,
        max_input_queue_frames=2,
        max_output_queue_frames=2,
        ownership_validator=lambda sid, gen: active_gen.get(sid) == gen,
    )

    # 8kHz mu-law converted to 16kHz PCM16 cleanly
    mulaw_20ms = b"\xff" * 160
    qsize = pipe.push_input(
        AudioInputFrame(
            tenant_id="tenant-a",
            session_id="sess-p",
            correlation_id="corr-p",
            sequence=0,
            timestamp_ns=100,
            sample_rate=8000,
            channels=1,
            encoding=AudioEncoding.MULAW,
            frame_duration_ms=20,
            data=mulaw_20ms,
            fencing_generation=3,
        )
    )
    assert qsize == 1
    norm = pipe.input_queue.get_nowait()
    assert norm.sample_rate == 16000 and norm.encoding == AudioEncoding.PCM_S16LE
    assert len(norm.data) == 640

    # Duplicate sequence rejected
    with pytest.raises(SpeechValidationError):
        pipe.push_input(
            AudioInputFrame(
                tenant_id="tenant-a",
                session_id="sess-p",
                correlation_id="corr-p",
                sequence=0,
                timestamp_ns=101,
                sample_rate=16000,
                data=_pcm16_sine(16000, 20),
                fencing_generation=3,
            )
        )

    # Stale fencing generation frame rejected
    with pytest.raises(SpeechSessionOwnershipError):
        pipe.push_input(
            AudioInputFrame(
                tenant_id="tenant-a",
                session_id="sess-p",
                correlation_id="corr-p",
                sequence=1,
                timestamp_ns=102,
                sample_rate=16000,
                data=_pcm16_sine(16000, 20),
                fencing_generation=2,
            )
        )

    # Queue saturation backpressure
    pcm_in = _pcm16_sine(16000, 20)
    pipe.push_input(
        AudioInputFrame(
            tenant_id="tenant-a",
            session_id="sess-p",
            correlation_id="corr-p",
            sequence=1,
            timestamp_ns=103,
            sample_rate=16000,
            data=pcm_in,
            fencing_generation=3,
        )
    )
    pipe.push_input(
        AudioInputFrame(
            tenant_id="tenant-a",
            session_id="sess-p",
            correlation_id="corr-p",
            sequence=2,
            timestamp_ns=104,
            sample_rate=16000,
            data=pcm_in,
            fencing_generation=3,
        )
    )
    with pytest.raises(SpeechBackpressureError):
        pipe.push_input(
            AudioInputFrame(
                tenant_id="tenant-a",
                session_id="sess-p",
                correlation_id="corr-p",
                sequence=3,
                timestamp_ns=105,
                sample_rate=16000,
                data=pcm_in,
                fencing_generation=3,
            )
        )

    # Utterance barge-in flush prevents old utterance chunk emission
    pipe.begin_utterance("utt-old")
    from src.voice_engine.contracts import SpeechGenerationChunk

    old_chunk = SpeechGenerationChunk(
        tenant_id="tenant-a",
        session_id="sess-p",
        correlation_id="corr-p",
        utterance_id="utt-old",
        engine_id="cartesia-sonic3",
        sequence=0,
        timestamp_ns=200,
        audio_bytes=_pcm16_sine(24000, 20),
        sample_rate=24000,
        frame_duration_ms=20,
    )
    assert pipe.push_tts_chunk(old_chunk) is True
    assert pipe.flush_on_barge_in() == 1
    assert pipe.push_tts_chunk(old_chunk) is False  # stale utterance rejected!

    # LiveKit bridge + MediaEgressGate integration
    gate = MediaEgressGate(
        carrier="livekit",
        fencing_generation=3,
        generation_validator=lambda g: active_gen.get("sess-p") == g,
        strict_mode=True,
    )
    source = FakeLiveKitAudioSource()
    ctx = _session_ctx(tenant_id="tenant-a", session_id="sess-p", sample_rate=16000, fencing_generation=3)
    bridge = LiveKitVoiceEngineBridge(
        session=ctx,
        pipeline=pipe,
        publication_gate=gate,
        audio_source=source,
        frame_builder=lambda b, sr, ch: {"bytes": b, "sr": sr, "ch": ch},
    )

    out_frame = AudioOutputFrame(
        tenant_id="tenant-a",
        session_id="sess-p",
        correlation_id="corr-p",
        utterance_id="utt-new",
        sequence=0,
        timestamp_ns=300,
        sample_rate=24000,
        data=_pcm16_sine(24000, 20),
        fencing_generation=3,
    )
    res_ok = await bridge.publish_output_frame(out_frame)
    assert res_ok.completed is True and len(source.captured) == 1

    # Simulate takeover -> generation 4 invalidates generation 3 immediately
    active_gen["sess-p"] = 4
    res_fenced = await bridge.publish_output_frame(out_frame)
    assert res_fenced.rejected_before_dispatch is True
    assert source.clear_calls >= 1

    # Hung shutdown cleanup raises SpeechTimeoutError cleanly
    async def hung_close():
        await asyncio.sleep(5.0)

    with pytest.raises(SpeechTimeoutError):
        await pipe.close_with_timeout(cleanup_coros=(hung_close(),), timeout_sec=0.05)


# ---------------------------------------------------------------------------
# E & G3. Prometheus Exporter & Opt-In Benchmark Gate
# ---------------------------------------------------------------------------

def test_prometheus_exporter_bounded_labels_and_idempotence():
    exp1 = get_voice_engine_metrics_exporter()
    exp2 = get_voice_engine_metrics_exporter()
    assert exp1 is exp2

    exp1.record_usage_metrics(
        SpeechUsageMetrics(
            tenant_id="secret_raw_tenant_xyz",
            agent_id="agent-1",
            session_id="sess-1",
            correlation_id="corr-1",
            operation=EngineOperation.STREAMING_TTS,
            engine_id="cartesia-sonic3",
            model_id="sonic-3",
            ttfa_ms=150.0,
            stt_latency_ms=80.0,
            llm_ttft_ms=110.0,
            tts_latency_ms=300.0,
            end_to_end_turn_ms=520.0,
            rtf=0.25,
            cancellation_latency_ms=35.0,
            queue_depth=2,
            memory_mb=128.5,
            gpu_memory_mb=0.0,
        )
    )
    exp1.record_error(provider="cartesia-sonic3", operation="streaming_tts", result="timeout")
    prom = exp1.export_combined_prometheus_text()
    assert "nexus_voice_tts_ttfa_seconds_bucket" in prom
    assert "nexus_voice_provider_timeouts_total" in prom
    assert "secret_raw_tenant_xyz" not in prom


@pytest.mark.asyncio
async def test_real_provider_benchmark_runner_refuses_without_opt_in(monkeypatch):
    monkeypatch.delenv("REAL_PROVIDER_BENCHMARKS_ENABLED", raising=False)
    assert is_real_provider_benchmark_enabled() is False

    async def dummy_conn(_u, _h, _t):
        return FakeWebSocketConnection()

    tts = CartesiaStreamingTTS(api_key="dummy", ws_connector=dummy_conn)
    with pytest.raises(SpeechUnauthorizedError):
        await run_tts_qualification_benchmark(
            engine=tts,
            text_prompts=["Hello"],
            voice_id="v1",
            api_key_present=True,
        )

    monkeypatch.setenv("REAL_PROVIDER_BENCHMARKS_ENABLED", "true")
    with pytest.raises(SpeechUnauthorizedError):
        await run_tts_qualification_benchmark(
            engine=tts,
            text_prompts=["Hello"],
            voice_id="v1",
            api_key_present=False,
        )
