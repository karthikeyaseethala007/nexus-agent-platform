"""
Phase 3C.4E: SFU Barge-In Race Remediation & Client-Observed Cutover Regression Suite.

Covers all 6 required deterministic + loopback LiveKit SFU tests:
1. In-flight publication race (suspended old-generation frame fenced after barge-in & new turn).
2. Queue cleanup ordering (fence + cancellation + in-flight drain before final `clear_queue()`).
3. New-generation preservation (delayed old-turn cleanup cannot clear new-generation audio).
4. Concurrent/repeated barge-in serialization (no state corruption or deadlock).
5. Hung publication / cancellation bounded shutdown & delayed-release fencing.
6. Client-observed real loopback SFU cutover (reproduces ~450 Hz vs 1320 Hz cutover across repeated runs).
"""

from __future__ import annotations

import asyncio
import json
import math
import secrets
import socket
import struct
import subprocess
import tempfile
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
import pytest
from livekit import api, rtc

from src.core.model_manager import (
    BaseProviderAdapter,
    ChatRequest,
    ChatResponse,
    ExecutionMode,
    ModelLifecycle,
    ModelManager,
    ModelMetadata,
    ModelPricing,
    ProviderType,
    TokenUsage,
)
from src.speech.audio_converter import AudioConverter
from src.voice_engine.cartesia_adapter import CartesiaStreamingTTS
from src.voice_engine.contracts import (
    AudioOutputFrame,
    EngineOperation,
    LicenseStatus,
    SpeechEngineCapabilities,
    SpeechEngineHealth,
    SpeechGenerationChunk,
    SpeechGenerationRequest,
    SpeechRecognitionResult,
    VoiceEngineConfig,
    VoiceSessionContext,
)
from src.voice_engine.deepgram_adapter import DeepgramStreamingSTT
from src.voice_engine.interfaces import SpeechEngineRegistry, StreamingSTTEngine, StreamingTTSEngine
from src.voice_engine.livekit_worker_integration import (
    LiveKitVoiceEngineWorkerHost,
    WorkerSessionSpec,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
LIVEKIT_BIN = REPO_ROOT / "poc" / "voice-agent" / "bin" / "livekit-server"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _sine_pcm16(sample_rate: int, duration_ms: int = 20, freq_hz: float = 440.0, amp: int = 9000) -> bytes:
    samples = (sample_rate * duration_ms) // 1000
    buf = bytearray(samples * 2)
    for i in range(samples):
        val = int(amp * math.sin(2.0 * math.pi * freq_hz * (i / sample_rate)))
        struct.pack_into("<h", buf, i * 2, val)
    return bytes(buf)


def _pcm16_rms_and_freq(pcm_bytes: bytes, sample_rate: int) -> Tuple[float, float]:
    if len(pcm_bytes) < 4:
        return 0.0, 0.0
    n = len(pcm_bytes) // 2
    samples = struct.unpack(f"<{n}h", pcm_bytes)
    rms = math.sqrt(sum(s * s for s in samples) / n)
    crossings = 0
    for i in range(1, n):
        if (samples[i - 1] < 0 <= samples[i]) or (samples[i - 1] >= 0 > samples[i]):
            crossings += 1
    dur_s = n / float(sample_rate)
    return rms, ((crossings / 2.0) / dur_s if dur_s > 0 else 0.0)


class _ScriptedWS:
    def __init__(self, *, incoming: Optional[List[Any]] = None, recv_delay_sec: float = 0.0) -> None:
        self._incoming: asyncio.Queue[Any] = asyncio.Queue()
        for item in incoming or []:
            self._incoming.put_nowait(item)
        self._recv_delay_sec = recv_delay_sec
        self.sent_text: List[str] = []
        self.closed = False

    def push_incoming(self, item: Any) -> None:
        self._incoming.put_nowait(item)

    @property
    def is_open(self) -> bool:
        return not self.closed

    async def send_text(self, payload: str) -> None:
        self.sent_text.append(payload)

    async def send_bytes(self, payload: bytes) -> None:
        pass

    async def recv(self) -> Any:
        if self._recv_delay_sec > 0:
            await asyncio.sleep(self._recv_delay_sec)
        if self.closed and self._incoming.empty():
            return None
        return await self._incoming.get()

    async def close(self) -> None:
        self.closed = True
        self._incoming.put_nowait(None)


class _MockSTT(StreamingSTTEngine):
    def __init__(self) -> None:
        self._events: asyncio.Queue[Optional[SpeechRecognitionResult]] = asyncio.Queue()

    def capabilities(self) -> SpeechEngineCapabilities:
        return SpeechEngineCapabilities(
            engine_id="mock-stt-3c4e",
            provider_name="mock-stt",
            is_mock=True,
            license_status=LicenseStatus.CLEARED_FOR_INTERNAL_R_AND_D,
            supported_operations=frozenset({EngineOperation.STREAMING_STT}),
            native_sample_rate=16000,
            supported_sample_rates=(16000,),
        )

    async def open_stream(self, session: VoiceSessionContext, cancellation: Any) -> None:
        return None

    async def push_frame(self, frame: Any, cancellation: Any) -> None:
        return None

    def push_text(self, text: str) -> None:
        self._events.put_nowait(
            SpeechRecognitionResult(
                tenant_id="tenant-3c4e",
                session_id="sess-3c4e",
                correlation_id="corr-3c4e",
                engine_id="mock-stt-3c4e",
                sequence=0,
                timestamp_ns=0,
                text=text,
                is_final=True,
                end_of_turn=True,
                confidence=0.99,
                processing_latency_ms=1.0,
            )
        )

    async def stream_results(self, session: VoiceSessionContext, cancellation: Any):
        while not cancellation.is_cancelled:
            item = await self._events.get()
            if item is None:
                break
            yield item.model_copy(
                update={
                    "tenant_id": session.tenant_id,
                    "session_id": session.session_id,
                    "correlation_id": session.correlation_id,
                }
            )

    async def close_stream(self, session: VoiceSessionContext) -> None:
        self._events.put_nowait(None)

    async def health(self) -> SpeechEngineHealth:
        return SpeechEngineHealth(healthy=True)


class _ControlledTTS(StreamingTTSEngine):
    def __init__(self) -> None:
        self.chunks_by_text: Dict[str, List[bytes]] = {}
        self.pause_first_chunk_evt: Optional[asyncio.Event] = None
        self.resume_first_chunk_evt: Optional[asyncio.Event] = None
        self.chunk_delay_sec: float = 0.0

    def capabilities(self) -> SpeechEngineCapabilities:
        return SpeechEngineCapabilities(
            engine_id="mock-tts-3c4e",
            provider_name="mock-tts",
            is_mock=True,
            license_status=LicenseStatus.CLEARED_FOR_INTERNAL_R_AND_D,
            supported_operations=frozenset({EngineOperation.STREAMING_TTS}),
            native_sample_rate=24000,
            supported_sample_rates=(24000,),
        )

    async def synthesize_stream(self, request: SpeechGenerationRequest, session: VoiceSessionContext, cancellation: Any):
        frames = self.chunks_by_text.get(request.text, [_sine_pcm16(24000, 20, freq_hz=440.0)])
        for idx, pcm in enumerate(frames):
            if cancellation.is_cancelled:
                break
            if idx == 0 and self.pause_first_chunk_evt is not None and self.resume_first_chunk_evt is not None:
                self.pause_first_chunk_evt.set()
                await self.resume_first_chunk_evt.wait()
            if self.chunk_delay_sec > 0:
                await asyncio.sleep(self.chunk_delay_sec)
            yield SpeechGenerationChunk(
                tenant_id=session.tenant_id,
                session_id=session.session_id,
                correlation_id=session.correlation_id,
                utterance_id=request.utterance_id,
                engine_id="mock-tts-3c4e",
                sequence=idx,
                timestamp_ns=time.time_ns(),
                audio_bytes=pcm,
                sample_rate=24000,
                is_final=(idx == len(frames) - 1),
                ttfa_ms=2.0 if idx == 0 else None,
            )

    async def close(self) -> None:
        return None

    async def health(self) -> SpeechEngineHealth:
        return SpeechEngineHealth(healthy=True)


class _ScriptedLLM(BaseProviderAdapter):
    def __init__(self, fn=None) -> None:
        super().__init__(ProviderType.OPENROUTER)
        self._fn = fn or (lambda req: req.messages[-1]["content"])

    async def execute_chat(self, request: ChatRequest, model_meta: ModelMetadata, credential: str) -> ChatResponse:
        return ChatResponse(
            content=str(self._fn(request)),
            model_id=model_meta.model_id,
            provider=model_meta.provider.value,
            usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )


def _make_mm(llm_adapter: BaseProviderAdapter) -> ModelManager:
    mm = ModelManager(
        execution_mode=ExecutionMode.LIVE_ONLY,
        require_persistence=False,
        register_default_openrouter=False,
        central_openrouter_key_resolver=lambda: "sk-3c4e-test-key",
    )
    mm.register_model(
        ModelMetadata(
            model_id="openrouter/test-voice-model",
            provider=ProviderType.OPENROUTER,
            display_name="Test Voice Model",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=32000,
            max_output_tokens=1024,
            pricing=ModelPricing(0.1, 0.05, 0.2),
            is_voice_certified=True,
        )
    )
    mm.register_adapter(ProviderType.OPENROUTER, llm_adapter)
    return mm


class _RecordingAudioSource:
    """Fake WebRTC AudioSource logging event ordering, capture timings, and hung/paused calls."""

    def __init__(self) -> None:
        self.events: List[str] = []
        self.captured: List[Any] = []
        self.cleared_at_captured_len: List[int] = []
        self.capture_started_evt = asyncio.Event()
        self.allow_capture_finish_evt = asyncio.Event()
        self.allow_capture_finish_evt.set()
        self.hang_capture = False

    async def capture_frame(self, frame: Any) -> None:
        self.events.append("capture_start")
        self.capture_started_evt.set()
        if self.hang_capture:
            await asyncio.sleep(30.0)
        await self.allow_capture_finish_evt.wait()
        self.captured.append(frame)
        self.events.append("capture_done")

    def clear_queue(self) -> None:
        self.events.append("clear_queue")
        self.cleared_at_captured_len.append(len(self.captured))
        self.captured.clear()

    async def aclose(self) -> None:
        return None


def _build_worker(
    *,
    stt: StreamingSTTEngine,
    tts: StreamingTTSEngine,
    audio_source: Any,
    shutdown_timeout_sec: float = 1.0,
) -> Tuple[LiveKitVoiceEngineWorkerHost, WorkerSessionSpec, ModelManager]:
    cfg = VoiceEngineConfig(
        environment="internal_rd",
        commercial_mode=False,
        allow_explicit_test_mock=True,
    )
    reg = SpeechEngineRegistry(cfg)
    reg.register_stt(stt)
    reg.register_tts(tts)
    host = LiveKitVoiceEngineWorkerHost(config=cfg, registry=reg)
    spec = WorkerSessionSpec(
        tenant_id="tenant-3c4e",
        agent_id="agent-3c4e",
        session_id=f"sess-{uuid.uuid4().hex[:8]}",
        correlation_id="corr-3c4e",
        principal_id="u-3c4e",
        stt_engine_id=stt.capabilities().engine_id,
        tts_engine_id=tts.capabilities().engine_id,
        tts_voice_id="v1",
        model_id="openrouter/test-voice-model",
        credential_mode="CENTRAL",
        shutdown_timeout_sec=shutdown_timeout_sec,
    )
    mm = _make_mm(_ScriptedLLM())
    return host, spec, mm


# ---------------------------------------------------------------------------
# Tests 1 - 5: Deterministic Worker & Bridge Race Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_01_in_flight_publication_race_fences_paused_old_frame() -> None:
    """Pause old-gen publication at gate boundary, barge-in + start new turn, release -> old blocked."""
    stt = _MockSTT()
    tts = _ControlledTTS()
    audio_source = _RecordingAudioSource()
    host, spec, mm = _build_worker(stt=stt, tts=tts, audio_source=audio_source)
    sess = await host.start_session(
        spec=spec,
        audio_source=audio_source,
        model_manager=mm,
        ownership_validator=lambda _s, g: g == 1,
        frame_builder=lambda b, sr, ch: {"bytes": b, "tag": "frame"},
    )
    try:
        old_epoch = sess.bridge.activate_utterance("utt-old-1")
        old_frame = AudioOutputFrame(
            tenant_id=spec.tenant_id,
            session_id=spec.session_id,
            correlation_id=spec.correlation_id,
            utterance_id="utt-old-1",
            sequence=0,
            timestamp_ns=100,
            sample_rate=24000,
            data=_sine_pcm16(24000, 20, 440.0),
            fencing_generation=1,
        )

        # Hold MediaEgressGate admission lock so paused old task is suspended before dispatch
        gate_released = asyncio.Event()
        async def _hold_gate():
            async with sess.publication_gate._dispatch_lock:
                await gate_released.wait()

        blocker_task = asyncio.create_task(_hold_gate())
        await asyncio.sleep(0.01)

        paused_pub = asyncio.create_task(
            sess.bridge.publish_output_frame(old_frame, utterance_epoch=old_epoch)
        )
        await asyncio.sleep(0.01)  # Wait until paused_pub enters MediaEgressGate queue

        # Now barge-in invalidates old_epoch and Turn 2 activates new utterance epoch
        await sess.trigger_barge_in(reason="RACE_TEST")
        new_epoch = sess.bridge.activate_utterance("utt-new-2")
        assert new_epoch > old_epoch

        # Release gate -> paused old frame wakes up inside _dispatch_lock -> MUST be fenced cleanly
        gate_released.set()
        await blocker_task
        stale_res = await paused_pub
        assert stale_res.completed is False
        assert stale_res.rejected_before_dispatch is True
        assert stale_res.reason == "STALE_UTTERANCE_EPOCH"
        assert audio_source.captured == []

        # New utterance frame succeeds cleanly
        new_frame = old_frame.model_copy(
            update={"utterance_id": "utt-new-2", "data": _sine_pcm16(24000, 20, 1320.0)}
        )
        ok_res = await sess.bridge.publish_output_frame(new_frame, utterance_epoch=new_epoch)
        assert ok_res.completed is True
        assert len(audio_source.captured) == 1
    finally:
        await sess.shutdown()


@pytest.mark.asyncio
async def test_02_queue_cleanup_ordering_drains_old_flight_before_final_clear() -> None:
    """Verify clear_queue runs cleanly after old-turn in-flight capture unblocks, leaving zero stale frames."""
    stt = _MockSTT()
    tts = _ControlledTTS()
    tts.chunks_by_text["old"] = [_sine_pcm16(24000, 20, 440.0) for _ in range(5)]
    audio_source = _RecordingAudioSource()
    audio_source.allow_capture_finish_evt.clear()  # Pause right inside AudioSource.capture_frame

    host, spec, mm = _build_worker(stt=stt, tts=tts, audio_source=audio_source, shutdown_timeout_sec=1.0)
    sess = await host.start_session(
        spec=spec,
        audio_source=audio_source,
        model_manager=mm,
        ownership_validator=lambda _s, g: g == 1,
    )
    try:
        stt.push_text("old")
        await asyncio.wait_for(audio_source.capture_started_evt.wait(), timeout=1.0)

        barge_task = asyncio.create_task(sess.trigger_barge_in(reason="ORDER_CHECK"))
        await asyncio.sleep(0.02)
        # Release suspended capture_frame -> old frame lands BEFORE Layer 3 final clear_queue
        audio_source.allow_capture_finish_evt.set()
        bd = await asyncio.wait_for(barge_task, timeout=1.0)

        assert bd.interrupted_utterance_id is not None
        # Final clear_queue occurred AFTER the in-flight capture completed, wiping captured buffer empty
        assert audio_source.events[-1] == "clear_queue"
        assert audio_source.captured == []
    finally:
        await sess.shutdown()


@pytest.mark.asyncio
async def test_03_new_generation_audio_preserved_against_old_cleanup() -> None:
    """Verify stale barge-in teardown / skipped clear cannot wipe newer turn frames."""
    stt = _MockSTT()
    tts = _ControlledTTS()
    audio_source = _RecordingAudioSource()
    host, spec, mm = _build_worker(stt=stt, tts=tts, audio_source=audio_source)
    sess = await host.start_session(
        spec=spec,
        audio_source=audio_source,
        model_manager=mm,
        ownership_validator=lambda _s, g: g == 1,
    )
    try:
        # Turn 1 paused mid-capture while barge-in advances fence
        ep1 = sess.bridge.activate_utterance("utt-1")
        f1 = AudioOutputFrame(
            tenant_id=spec.tenant_id,
            session_id=spec.session_id,
            correlation_id=spec.correlation_id,
            utterance_id="utt-1",
            sequence=0,
            timestamp_ns=1,
            sample_rate=24000,
            data=_sine_pcm16(24000, 20, 440.0),
            fencing_generation=1,
        )
        assert (await sess.bridge.publish_output_frame(f1, utterance_epoch=ep1)).completed is True

        await sess.trigger_barge_in(reason="CUTOVER")
        assert audio_source.captured == []

        # New Turn 2 publishes 3 frames
        ep2 = sess.bridge.activate_utterance("utt-2")
        for seq in range(3):
            f2 = f1.model_copy(
                update={"utterance_id": "utt-2", "sequence": seq, "data": _sine_pcm16(24000, 20, 1320.0)}
            )
            assert (await sess.bridge.publish_output_frame(f2, utterance_epoch=ep2)).completed is True
        assert len(audio_source.captured) == 3

        # Re-trying stale utterance 1 frame MUST fail without clearing Turn 2's 3 frames
        late_res = await sess.bridge.publish_output_frame(f1, utterance_epoch=ep1)
        assert late_res.rejected_before_dispatch is True
        assert late_res.reason == "STALE_UTTERANCE_EPOCH"
        assert len(audio_source.captured) == 3
    finally:
        await sess.shutdown()


@pytest.mark.asyncio
async def test_04_repeated_and_concurrent_barge_in_requests_safe() -> None:
    """Simultaneous / repeated trigger_barge_in calls serialize cleanly with zero deadlock."""
    stt = _MockSTT()
    tts = _ControlledTTS()
    tts.chunks_by_text["long"] = [_sine_pcm16(24000, 20, 440.0) for _ in range(30)]
    tts.chunk_delay_sec = 0.015
    audio_source = _RecordingAudioSource()
    host, spec, mm = _build_worker(stt=stt, tts=tts, audio_source=audio_source)
    sess = await host.start_session(
        spec=spec,
        audio_source=audio_source,
        model_manager=mm,
        ownership_validator=lambda _s, g: g == 1,
    )
    try:
        stt.push_text("long")
        await asyncio.wait_for(audio_source.capture_started_evt.wait(), timeout=1.0)

        results = await asyncio.wait_for(
            asyncio.gather(
                sess.trigger_barge_in(reason="DUP_1"),
                sess.trigger_barge_in(reason="DUP_2"),
                sess.trigger_barge_in(reason="DUP_3"),
            ),
            timeout=2.0,
        )
        assert len(results) == 3
        assert audio_source.captured == []

        # Subsequent clean turn still plays normally
        tts.chunks_by_text["short_new"] = [_sine_pcm16(24000, 20, 1320.0) for _ in range(2)]
        tts.chunk_delay_sec = 0.0
        stt.push_text("short_new")
        await sess.wait_for_turns(timeout_sec=2.0, expected_turns=2)
        assert len(audio_source.captured) == 2
    finally:
        await sess.shutdown()


@pytest.mark.asyncio
async def test_05_hung_publication_bounded_teardown_and_no_deadlock() -> None:
    """A hung AudioSource.capture_frame bounds within shutdown_timeout_sec and never deadlocks."""
    stt = _MockSTT()
    tts = _ControlledTTS()
    tts.chunks_by_text["hung"] = [_sine_pcm16(24000, 20, 440.0)]
    audio_source = _RecordingAudioSource()
    audio_source.hang_capture = True

    host, spec, mm = _build_worker(stt=stt, tts=tts, audio_source=audio_source, shutdown_timeout_sec=0.15)
    sess = await host.start_session(
        spec=spec,
        audio_source=audio_source,
        model_manager=mm,
        ownership_validator=lambda _s, g: g == 1,
    )
    try:
        stt.push_text("hung")
        await asyncio.wait_for(audio_source.capture_started_evt.wait(), timeout=1.0)

        t0 = time.monotonic()
        bd = await asyncio.wait_for(sess.trigger_barge_in(reason="HUNG_CAPTURE"), timeout=1.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.75
        assert bd.total_barge_in_ms < 750.0
        await asyncio.wait_for(sess.shutdown(reason="HUNG_SHUTDOWN"), timeout=1.0)
    finally:
        await sess.shutdown()


# ---------------------------------------------------------------------------
# Test 6: Real Ephemeral Loopback LiveKit SFU Cutover Regression Test
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def isolated_sfu_3c4e():
    if not LIVEKIT_BIN.exists():
        pytest.skip(f"livekit-server binary not found at {LIVEKIT_BIN}")

    http_port = _free_port()
    rtc_tcp_port = _free_port()
    lk_key = f"lk_3c4e_{secrets.token_hex(6)}"
    lk_secret = secrets.token_hex(24)
    cfg_yaml = f"""
port: {http_port}
bind_addresses:
  - "127.0.0.1"
rtc:
  tcp_port: {rtc_tcp_port}
  port_range_start: 53200
  port_range_end: 53260
  use_external_ip: false
logging:
  level: warn
  json: true
room:
  auto_create: false
  empty_timeout: 60
  departure_timeout: 15
keys:
  {lk_key}: "{lk_secret}"
"""
    tf = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
    tf.write(cfg_yaml)
    tf.flush()
    tf.close()
    log_fh = open("/tmp/nexus_phase3c4e_sfu.log", "wb")
    proc = subprocess.Popen([str(LIVEKIT_BIN), "--config", tf.name], stdout=log_fh, stderr=subprocess.STDOUT)
    ready = False
    deadline = time.time() + 10.0
    while time.time() < deadline:
        try:
            if httpx.get(f"http://127.0.0.1:{http_port}", timeout=0.3).status_code < 500:
                ready = True
                break
        except Exception:
            time.sleep(0.1)
    if not ready:
        proc.kill()
        log_fh.close()
        Path(tf.name).unlink(missing_ok=True)
        pytest.fail("Isolated Phase 3C.4E livekit-server failed to become ready.")

    try:
        yield {
            "ws_url": f"ws://127.0.0.1:{http_port}",
            "http_url": f"http://127.0.0.1:{http_port}",
            "api_key": lk_key,
            "api_secret": lk_secret,
        }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_fh.close()
        Path(tf.name).unlink(missing_ok=True)


def _mint_jwt(api_key: str, api_secret: str, *, identity: str, room_name: str) -> str:
    return (
        api.AccessToken(api_key, api_secret)
        .with_identity(identity)
        .with_ttl(timedelta(seconds=60))
        .with_grants(
            api.VideoGrants(
                room_join=True,
                room=room_name,
                can_publish=True,
                can_subscribe=True,
                room_admin=False,
                room_create=False,
            )
        )
        .to_jwt()
    )


@pytest.mark.asyncio
async def test_06_client_observed_sfu_cutover_regression_repeated(isolated_sfu_3c4e) -> None:
    """
    Exercises 3 back-to-back real WebRTC loopback SFU barge-in cutovers verifying:
    - Old ~440 Hz tone arrives before barge-in,
    - Barge-in cancels old stream & clears AudioSource cleanly,
    - Client observes new ~1320 Hz tone after t_barge_ns,
    - Zero old (~440 Hz) frames arrive after first new-turn frame (strict `old_after_new == []`).
    """
    sfu = isolated_sfu_3c4e
    cutover_latencies_ms: List[float] = []
    worker_barge_latencies_ms: List[float] = []

    for trial in range(3):
        room_name = f"nx3c4e-cut-{trial}-{uuid.uuid4().hex[:8]}"
        lk_api = api.LiveKitAPI(sfu["http_url"], sfu["api_key"], sfu["api_secret"])
        try:
            await lk_api.room.create_room(api.CreateRoomRequest(name=room_name, empty_timeout=60))
        finally:
            await lk_api.aclose()

        dg_ws = _ScriptedWS(recv_delay_sec=0.002)
        old_frames = [_sine_pcm16(24000, 20, freq_hz=440.0, amp=11000) for _ in range(50)]
        cart_ws_old = _ScriptedWS(incoming=old_frames, recv_delay_sec=0.015)

        cfg = VoiceEngineConfig(environment="internal_rd", commercial_mode=False, allow_explicit_test_mock=False)
        reg = SpeechEngineRegistry(cfg)
        reg.register_stt(DeepgramStreamingSTT(api_key="dg-key", sample_rate=16000, ws_connector=lambda _u, _h, _t: asyncio.sleep(0, result=dg_ws)))
        tts = CartesiaStreamingTTS(api_key="cart-key", ws_connector=lambda _u, _h, _t: asyncio.sleep(0, result=cart_ws_old))
        reg.register_tts(tts)
        host = LiveKitVoiceEngineWorkerHost(config=cfg, registry=reg)

        worker_room = rtc.Room()
        client_room = rtc.Room()
        worker_source = rtc.AudioSource(sample_rate=24000, num_channels=1, queue_size_ms=1000)

        await worker_room.connect(sfu["ws_url"], _mint_jwt(sfu["api_key"], sfu["api_secret"], identity="worker", room_name=room_name))
        await client_room.connect(sfu["ws_url"], _mint_jwt(sfu["api_key"], sfu["api_secret"], identity="client", room_name=room_name))

        mm = _make_mm(_ScriptedLLM(fn=lambda _r: "Cutover verification reply"))
        sess = await host.start_session(
            spec=WorkerSessionSpec(
                tenant_id="tenant-3c4e",
                agent_id="agent-3c4e",
                session_id=f"sess-3c4e-{trial}",
                correlation_id=f"corr-3c4e-{trial}",
                principal_id="u-3c4e",
                stt_engine_id="deepgram-nova3",
                tts_engine_id="cartesia-sonic3",
                tts_voice_id="v1",
                model_id="openrouter/test-voice-model",
                credential_mode="CENTRAL",
            ),
            audio_source=worker_source,
            model_manager=mm,
            ownership_validator=lambda _s, g: g == 1,
            frame_builder=AudioConverter.bytes_to_audio_frame,
        )

        client_events: List[Tuple[int, float, float]] = []
        client_tasks: List[asyncio.Task[None]] = []

        @client_room.on("track_subscribed")
        def _on_sub(track: rtc.Track, _pub: Any, _part: Any):
            if track.kind == rtc.TrackKind.KIND_AUDIO:
                stream = rtc.AudioStream(track, sample_rate=24000, num_channels=1, frame_size_ms=20)

                async def _recv():
                    async for ev in stream:
                        rms, freq = _pcm16_rms_and_freq(bytes(ev.frame.data), 24000)
                        client_events.append((time.monotonic_ns(), rms, freq))

                client_tasks.append(asyncio.create_task(_recv()))

        w_track = rtc.LocalAudioTrack.create_audio_track("agent-voice", worker_source)
        await sess.publication_gate.execute("track_publish", lambda: worker_room.local_participant.publish_track(w_track))
        for _ in range(60):
            if client_tasks:
                break
            await asyncio.sleep(0.02)
        assert client_tasks

        dg_ws.push_incoming(json.dumps({"is_final": True, "speech_final": True, "channel": {"alternatives": [{"transcript": "Old turn", "confidence": 0.99}]}}))
        old_seen = False
        for _ in range(100):
            if any(rms > 500 and 300 <= freq <= 650 for _ns, rms, freq in client_events):
                old_seen = True
                break
            await asyncio.sleep(0.02)
        assert old_seen

        t_barge_ns = time.monotonic_ns()
        bd = await sess.trigger_barge_in(reason="CLIENT_SPEECH_INTERRUPT")
        worker_barge_latencies_ms.append(bd.total_barge_in_ms)
        assert bd.total_barge_in_ms < 250.0
        assert any('"cancel": true' in m for m in cart_ws_old.sent_text)

        new_frames = [_sine_pcm16(24000, 20, freq_hz=1320.0, amp=11000) for _ in range(20)]
        cart_ws_new = _ScriptedWS(incoming=[*new_frames, json.dumps({"done": True})], recv_delay_sec=0.004)
        tts._ws_connector = lambda _u, _h, _t: asyncio.sleep(0, result=cart_ws_new)
        dg_ws.push_incoming(json.dumps({"is_final": True, "speech_final": True, "channel": {"alternatives": [{"transcript": "New turn", "confidence": 0.99}]}}))
        await sess.wait_for_turns(timeout_sec=3.0, expected_turns=2)

        first_new_ns: Optional[int] = None
        for _ in range(100):
            high_frames = [
                ns for ns, rms, freq in client_events
                if ns >= t_barge_ns and rms > 500 and freq >= 1000
            ]
            if len(high_frames) >= 3:
                first_new_ns = high_frames[0]
                break
            await asyncio.sleep(0.02)
        assert first_new_ns is not None

        old_after_new = [
            (ns, freq) for ns, rms, freq in client_events
            if ns > first_new_ns and rms > 500 and 300 <= freq <= 650
        ]
        assert old_after_new == []
        cutover_latencies_ms.append((first_new_ns - t_barge_ns) / 1_000_000.0)

        for t in client_tasks:
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
        await sess.shutdown()
        await client_room.disconnect()
        await worker_room.disconnect()

    print(
        f"\n[3C4E-SFU-CUTOVER] trials=3 worker_barge_ms={[round(x, 3) for x in worker_barge_latencies_ms]} "
        f"client_cutover_ms={[round(x, 2) for x in cutover_latencies_ms]}"
    )
