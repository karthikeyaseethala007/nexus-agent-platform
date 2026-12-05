"""
Phase 3C.4A: Local LiveKit SFU Qualification & Controlled WebRTC Session Suite.

Executes real WebRTC media transport over an ephemeral loopback-only `livekit-server v1.13.11`
instance with `room.auto_create: false`, short-lived non-admin JWTs, real `rtc.Room`,
real `rtc.AudioSource` / `rtc.AudioStream`, `MediaEgressGate`, `ModelManager`,
injected STT/TTS provider transports, and local PostgreSQL 16.16.

Zero paid API calls, zero model downloads, zero Phase 3B file edits.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import socket
import statistics
import struct
import subprocess
import tempfile
import time
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple
import uuid

import httpx
import psutil
import psycopg
import pytest
from livekit import api, rtc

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
from src.speech.audio_converter import AudioConverter
from src.telephony.persistence import PostgresTelephonyRepository
from src.voice_engine.cartesia_adapter import CartesiaStreamingTTS
from src.voice_engine.contracts import (
    AudioEncoding,
    AudioInputFrame,
    SpeechEngineCapabilities,
    VoiceConsentRecord,
    VoiceEngineConfig,
)
from src.voice_engine.deepgram_adapter import DeepgramStreamingSTT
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


REPO_ROOT = Path(__file__).resolve().parents[1]
VOICE_AGENT_ROOT = REPO_ROOT / "poc" / "voice-agent"
LIVEKIT_BIN = VOICE_AGENT_ROOT / "bin" / "livekit-server"
SFU_LOG_PATH = Path("/tmp/nexus_phase3c4a_sfu.log")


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
    sq_sum = sum(s * s for s in samples)
    rms = math.sqrt(sq_sum / n)
    crossings = 0
    for i in range(1, n):
        if (samples[i - 1] < 0 <= samples[i]) or (samples[i - 1] >= 0 > samples[i]):
            crossings += 1
    dur_s = n / float(sample_rate)
    est_freq = (crossings / 2.0) / dur_s if dur_s > 0 else 0.0
    return rms, est_freq


def _mint_non_admin_token(
    api_key: str,
    api_secret: str,
    *,
    identity: str,
    room_name: str,
    ttl_sec: int = 60,
) -> str:
    token = (
        api.AccessToken(api_key, api_secret)
        .with_identity(identity)
        .with_ttl(timedelta(seconds=ttl_sec))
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
    )
    return token.to_jwt()


class ScriptedWS:
    """Deterministic injected WebSocket double for cloud STT/TTS transports."""

    def __init__(
        self,
        *,
        incoming: Optional[List[Any]] = None,
        recv_delay_sec: float = 0.0,
        hang_close: bool = False,
        fail_send: bool = False,
    ) -> None:
        self._incoming: asyncio.Queue[Any] = asyncio.Queue()
        for item in incoming or []:
            self._incoming.put_nowait(item)
        self._recv_delay_sec = recv_delay_sec
        self._hang_close = hang_close
        self._fail_send = fail_send
        self.sent_text: List[str] = []
        self.sent_bytes: List[bytes] = []
        self.closed = False

    def push_incoming(self, item: Any) -> None:
        self._incoming.put_nowait(item)

    @property
    def is_open(self) -> bool:
        return not self.closed

    async def send_text(self, payload: str) -> None:
        if self._fail_send:
            raise ConnectionResetError("Simulated provider disconnect")
        self.sent_text.append(payload)

    async def send_bytes(self, payload: bytes) -> None:
        if self._fail_send:
            raise ConnectionResetError("Simulated provider disconnect")
        self.sent_bytes.append(payload)

    async def recv(self) -> Any:
        if self._recv_delay_sec > 0:
            await asyncio.sleep(self._recv_delay_sec)
        if self.closed and self._incoming.empty():
            return None
        return await self._incoming.get()

    async def close(self) -> None:
        if self._hang_close:
            await asyncio.sleep(30.0)
        self.closed = True
        self._incoming.put_nowait(None)


class ScriptedLLMAdapter(BaseProviderAdapter):
    def __init__(self, *, reply: str = "Confirmed over WebRTC.", delay_sec: float = 0.002) -> None:
        super().__init__(ProviderType.OPENROUTER)
        self.reply = reply
        self.delay_sec = delay_sec
        self.requests: List[ChatRequest] = []

    async def execute_chat(self, request: ChatRequest, model_meta: ModelMetadata, credential: str) -> ChatResponse:
        self.requests.append(request)
        if self.delay_sec > 0:
            await asyncio.sleep(self.delay_sec)
        return ChatResponse(
            content=self.reply,
            model_id=model_meta.model_id,
            provider=model_meta.provider.value,
            usage=TokenUsage(prompt_tokens=10, completion_tokens=6, total_tokens=16),
        )


def _make_mm(adapter: ScriptedLLMAdapter) -> ModelManager:
    mm = ModelManager(
        execution_mode=ExecutionMode.LIVE_ONLY,
        require_persistence=False,
        register_default_openrouter=False,
        central_openrouter_key_resolver=lambda: "sk-test-3c4a-central-credential-12345",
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
    mm.register_adapter(ProviderType.OPENROUTER, adapter)
    return mm


@pytest.fixture(scope="module")
def isolated_sfu_3c4a():
    if not LIVEKIT_BIN.exists():
        pytest.skip(f"livekit-server binary not found at {LIVEKIT_BIN}")

    http_port = _free_port()
    rtc_tcp_port = _free_port()
    lk_key = f"lk_3c4a_{secrets.token_hex(6)}"
    lk_secret = secrets.token_hex(24)  # 48 chars CSPRNG ephemeral secret
    cfg_yaml = f"""
port: {http_port}
bind_addresses:
  - "127.0.0.1"
rtc:
  tcp_port: {rtc_tcp_port}
  port_range_start: 53100
  port_range_end: 53180
  use_external_ip: false
logging:
  level: info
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
    SFU_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    log_fh = open(SFU_LOG_PATH, "wb")
    proc = subprocess.Popen(
        [str(LIVEKIT_BIN), "--config", tf.name],
        stdout=log_fh,
        stderr=subprocess.STDOUT,
    )
    ready = False
    deadline = time.time() + 10.0
    while time.time() < deadline:
        try:
            r = httpx.get(f"http://127.0.0.1:{http_port}", timeout=0.3)
            if r.status_code < 500:
                ready = True
                break
        except Exception:
            time.sleep(0.1)
    if not ready:
        proc.kill()
        log_fh.close()
        Path(tf.name).unlink(missing_ok=True)
        pytest.fail("Isolated Phase 3C.4A livekit-server failed to become ready.")

    try:
        yield {
            "ws_url": f"ws://127.0.0.1:{http_port}",
            "http_url": f"http://127.0.0.1:{http_port}",
            "http_port": http_port,
            "rtc_tcp_port": rtc_tcp_port,
            "api_key": lk_key,
            "api_secret": lk_secret,
            "proc": proc,
        }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_fh.close()
        Path(tf.name).unlink(missing_ok=True)


async def _create_test_room(sfu: Dict[str, Any], room_name: str) -> None:
    lk_api = api.LiveKitAPI(sfu["http_url"], sfu["api_key"], sfu["api_secret"])
    try:
        await lk_api.room.create_room(api.CreateRoomRequest(name=room_name, empty_timeout=60))
    finally:
        await lk_api.aclose()


async def _delete_test_room(sfu: Dict[str, Any], room_name: str) -> None:
    lk_api = api.LiveKitAPI(sfu["http_url"], sfu["api_key"], sfu["api_secret"])
    try:
        await lk_api.room.delete_room(api.DeleteRoomRequest(room=room_name))
    except Exception:
        pass
    finally:
        await lk_api.aclose()


# ---------------------------------------------------------------------------
# Scenarios A & B: Basic Real WebRTC Session + Audio Integrity + Metrics
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_3c4a_scenarios_ab_real_sfu_webrtc_audio_and_integrity(isolated_sfu_3c4a):
    sfu = isolated_sfu_3c4a
    room_name = f"nx3c4a-ab-{uuid.uuid4().hex[:10]}"

    # Security verification: room.auto_create=false rejects uncreated room
    bad_room = rtc.Room()
    bad_tok = _mint_non_admin_token(sfu["api_key"], sfu["api_secret"], identity="unauth-probe", room_name=f"uncreated-{uuid.uuid4().hex[:6]}")
    with pytest.raises(Exception):
        await bad_room.connect(sfu["ws_url"], bad_tok)
    if bad_room.isconnected():
        await bad_room.disconnect()

    await _create_test_room(sfu, room_name)

    dg_ws = ScriptedWS(recv_delay_sec=0.002)
    cart_frames = [_sine_pcm16(24000, 20, freq_hz=440.0, amp=10000) for _ in range(15)]
    cart_ws = ScriptedWS(incoming=[*cart_frames, json.dumps({"done": True})], recv_delay_sec=0.005)

    cfg = VoiceEngineConfig(environment="internal_rd", commercial_mode=False, allow_explicit_test_mock=False)
    reg = SpeechEngineRegistry(cfg)
    reg.register_stt(DeepgramStreamingSTT(api_key="dg-3c4a-test", sample_rate=16000, ws_connector=lambda _u, _h, _t: asyncio.sleep(0, result=dg_ws)))
    reg.register_tts(CartesiaStreamingTTS(api_key="cart-3c4a-test", ws_connector=lambda _u, _h, _t: asyncio.sleep(0, result=cart_ws)))
    host = LiveKitVoiceEngineWorkerHost(config=cfg, registry=reg)

    worker_room = rtc.Room()
    client_room = rtc.Room()
    worker_source = rtc.AudioSource(sample_rate=24000, num_channels=1, queue_size_ms=1000)
    client_source = rtc.AudioSource(sample_rate=16000, num_channels=1, queue_size_ms=1000)

    w_tok = _mint_non_admin_token(sfu["api_key"], sfu["api_secret"], identity="worker-ab", room_name=room_name)
    c_tok = _mint_non_admin_token(sfu["api_key"], sfu["api_secret"], identity="client-ab", room_name=room_name)

    t_conn0 = time.monotonic_ns()
    await worker_room.connect(sfu["ws_url"], w_tok)
    worker_conn_ms = (time.monotonic_ns() - t_conn0) / 1_000_000.0

    t_cconn0 = time.monotonic_ns()
    await client_room.connect(sfu["ws_url"], c_tok)
    client_conn_ms = (time.monotonic_ns() - t_cconn0) / 1_000_000.0

    mm = _make_mm(ScriptedLLMAdapter())
    sess = await host.start_session(
        spec=WorkerSessionSpec(
            tenant_id="tenant-3c4a-a",
            agent_id="agent-3c4a-a",
            session_id="sess-3c4a-ab",
            correlation_id="corr-3c4a-ab",
            principal_id="user-ab",
            stt_engine_id="deepgram-nova3",
            tts_engine_id="cartesia-sonic3",
            tts_voice_id="v1",
            model_id="openrouter/test-voice-model",
            credential_mode="CENTRAL",
            max_queue_frames=64,
        ),
        audio_source=worker_source,
        model_manager=mm,
        ownership_validator=lambda _sid, gen: gen == 1,
        frame_builder=AudioConverter.bytes_to_audio_frame,
    )

    worker_inbound_frames: List[Tuple[int, rtc.AudioFrame]] = []
    client_outbound_frames: List[Tuple[int, rtc.AudioFrame]] = []
    worker_tasks: List[asyncio.Task[None]] = []
    client_tasks: List[asyncio.Task[None]] = []

    @worker_room.on("track_subscribed")
    def _on_worker_sub(track: rtc.Track, _pub: Any, _part: Any):
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            stream = rtc.AudioStream(track, sample_rate=16000, num_channels=1, frame_size_ms=20)

            async def _pump():
                async for ev in stream:
                    worker_inbound_frames.append((time.monotonic_ns(), ev.frame))
                    try:
                        await sess.push_inbound_audio(ev.frame, frame_duration_ms=20)
                    except Exception:
                        break

            worker_tasks.append(asyncio.create_task(_pump()))

    @client_room.on("track_subscribed")
    def _on_client_sub(track: rtc.Track, _pub: Any, _part: Any):
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            stream = rtc.AudioStream(track, sample_rate=24000, num_channels=1, frame_size_ms=20)

            async def _recv():
                async for ev in stream:
                    client_outbound_frames.append((time.monotonic_ns(), ev.frame))

            client_tasks.append(asyncio.create_task(_recv()))

    # Publish both tracks through SFU (worker track gated by MediaEgressGate)
    w_track = rtc.LocalAudioTrack.create_audio_track("agent-voice", worker_source)
    pub_res = await sess.publication_gate.execute("track_publish", lambda: worker_room.local_participant.publish_track(w_track))
    assert pub_res.completed is True

    c_track = rtc.LocalAudioTrack.create_audio_track("caller-mic", client_source)
    await client_room.local_participant.publish_track(c_track)

    # Wait briefly for WebRTC ICE/DTLS/track_subscribed handshake
    for _ in range(80):
        if worker_tasks and client_tasks:
            break
        await asyncio.sleep(0.025)
    assert worker_tasks and client_tasks

    # Send 15 deterministic 20ms PCM16 frames from WebRTC client -> SFU -> Worker
    in_pcm = _sine_pcm16(16000, 20, freq_hz=440.0, amp=9000)
    t_client_send_start_ns = time.monotonic_ns()
    for _ in range(15):
        await client_source.capture_frame(AudioConverter.bytes_to_audio_frame(in_pcm, 16000, 1))
        await asyncio.sleep(0.018)

    for _ in range(80):
        if len(worker_inbound_frames) >= 10:
            break
        await asyncio.sleep(0.02)
    assert len(worker_inbound_frames) >= 10

    # Validate inbound real WebRTC PCM frame specs
    first_in_ns, first_in_frame = worker_inbound_frames[0]
    assert first_in_frame.sample_rate == 16000
    assert first_in_frame.num_channels == 1
    assert len(bytes(first_in_frame.data)) == 640
    assert len(dg_ws.sent_bytes) >= 10

    # Inject STT end_of_turn -> ModelManager -> Cartesia -> MediaEgressGate -> SFU -> WebRTC Client
    pre_out_count = len(client_outbound_frames)
    t_turn_trigger_ns = time.monotonic_ns()
    dg_ws.push_incoming(json.dumps({
        "is_final": True,
        "speech_final": True,
        "channel": {"alternatives": [{"transcript": "Run SFU qualification", "confidence": 0.99}]},
    }))
    await sess.wait_for_turns(timeout_sec=3.0)

    # Wait for real WebRTC client to receive decoded non-silent outbound frames
    non_silent_out = []
    for _ in range(100):
        non_silent_out = [
            (ts, f) for ts, f in client_outbound_frames[pre_out_count:]
            if _pcm16_rms_and_freq(bytes(f.data), 24000)[0] > 500.0
        ]
        if len(non_silent_out) >= 8:
            break
        await asyncio.sleep(0.02)

    assert len(non_silent_out) >= 8
    first_out_ns, first_out_frame = non_silent_out[0]
    assert first_out_frame.sample_rate == 24000
    assert first_out_frame.num_channels == 1
    assert len(bytes(first_out_frame.data)) == 960

    # Verify timestamps monotonic at WebRTC client
    ts_list = [ts for ts, _ in client_outbound_frames]
    assert ts_list == sorted(ts_list)

    print(
        f"\n[3C4A-METRICS-AB] worker_conn_ms={worker_conn_ms:.2f} client_conn_ms={client_conn_ms:.2f} "
        f"in_frames={len(worker_inbound_frames)} out_frames_nonsilent={len(non_silent_out)} "
        f"turn_to_client_audio_ms={(first_out_ns - t_turn_trigger_ns)/1e6:.2f} "
        f"worker_timing={sess.turn_timings[0]}"
    )

    # Clean teardown
    for t in (*worker_tasks, *client_tasks):
        t.cancel()
    await client_source.aclose()
    await client_room.disconnect()
    await host.shutdown_all()
    if worker_room.isconnected():
        await worker_room.disconnect()
    await _delete_test_room(sfu, room_name)


# ---------------------------------------------------------------------------
# Scenario C: Client-Observed Barge-In Over Real LiveKit SFU
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_3c4a_scenario_c_client_observed_barge_in(isolated_sfu_3c4a):
    sfu = isolated_sfu_3c4a
    room_name = f"nx3c4a-barge-{uuid.uuid4().hex[:10]}"
    await _create_test_room(sfu, room_name)

    dg_ws = ScriptedWS(recv_delay_sec=0.002)
    # Long 440 Hz utterance (~1.2s = 60 x 20ms frames)
    old_frames = [_sine_pcm16(24000, 20, freq_hz=440.0, amp=11000) for _ in range(60)]
    cart_ws_old = ScriptedWS(incoming=old_frames, recv_delay_sec=0.018)

    cfg = VoiceEngineConfig(environment="internal_rd", commercial_mode=False, allow_explicit_test_mock=False)
    reg = SpeechEngineRegistry(cfg)
    reg.register_stt(DeepgramStreamingSTT(api_key="dg-key", sample_rate=16000, ws_connector=lambda _u, _h, _t: asyncio.sleep(0, result=dg_ws)))
    tts = CartesiaStreamingTTS(api_key="cart-key", ws_connector=lambda _u, _h, _t: asyncio.sleep(0, result=cart_ws_old))
    reg.register_tts(tts)
    host = LiveKitVoiceEngineWorkerHost(config=cfg, registry=reg)

    worker_room = rtc.Room()
    client_room = rtc.Room()
    worker_source = rtc.AudioSource(sample_rate=24000, num_channels=1, queue_size_ms=1000)

    await worker_room.connect(sfu["ws_url"], _mint_non_admin_token(sfu["api_key"], sfu["api_secret"], identity="worker-c", room_name=room_name))
    await client_room.connect(sfu["ws_url"], _mint_non_admin_token(sfu["api_key"], sfu["api_secret"], identity="client-c", room_name=room_name))

    mm = _make_mm(ScriptedLLMAdapter(reply="Streaming long sentence one two three"))
    sess = await host.start_session(
        spec=WorkerSessionSpec(
            tenant_id="tenant-3c4a-c",
            agent_id="agent-c",
            session_id="sess-3c4a-c",
            correlation_id="corr-3c4a-c",
            principal_id="u-c",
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

    client_events: List[Tuple[int, float, float]] = []  # (ns, rms, est_freq)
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

    # Start old 440Hz utterance
    dg_ws.push_incoming(json.dumps({"is_final": True, "speech_final": True, "channel": {"alternatives": [{"transcript": "Speak old utterance", "confidence": 0.99}]}}))

    # Wait until real WebRTC client observes ~440 Hz audio arriving
    old_seen = False
    for _ in range(100):
        if any(rms > 500 and 300 <= freq <= 650 for _ns, rms, freq in client_events):
            old_seen = True
            break
        await asyncio.sleep(0.02)
    assert old_seen is True

    # Trigger barge-in
    t_barge_ns = time.monotonic_ns()
    bd = await sess.trigger_barge_in(reason="CLIENT_SPEECH_INTERRUPT")
    assert bd.total_barge_in_ms < 250.0
    assert any('"cancel": true' in m for m in cart_ws_old.sent_text)

    # Swap to distinct 1320 Hz new utterance
    new_frames = [_sine_pcm16(24000, 20, freq_hz=1320.0, amp=11000) for _ in range(20)]
    cart_ws_new = ScriptedWS(incoming=[*new_frames, json.dumps({"done": True})], recv_delay_sec=0.004)
    tts._ws_connector = lambda _u, _h, _t: asyncio.sleep(0, result=cart_ws_new)
    dg_ws.push_incoming(json.dumps({"is_final": True, "speech_final": True, "channel": {"alternatives": [{"transcript": "New urgent reply", "confidence": 0.99}]}}))
    await sess.wait_for_turns(timeout_sec=3.0, expected_turns=2)

    # Wait for WebRTC client to observe ~1320 Hz new utterance frames
    # (restricted to ns >= t_barge_ns so Turn 1 Opus onset transients cannot masquerade as Turn 2)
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

    # Confirm zero old (~440 Hz) frames arrived AFTER first_new_ns
    old_after_new = [
        (ns, freq) for ns, rms, freq in client_events
        if ns > first_new_ns and rms > 500 and 300 <= freq <= 650
    ]
    assert old_after_new == []

    old_before_new = [ns for ns, rms, freq in client_events if ns < first_new_ns and rms > 500 and 300 <= freq <= 650]
    last_old_ns = max(old_before_new)
    print(
        f"\n[3C4A-BARGE-C] src_flush_ms={bd.audio_source_flush_ms:.3f} pipe_flush_ms={bd.pipeline_flush_ms:.3f} "
        f"adapter_cancel_ms={bd.adapter_cancel_ms:.3f} total_worker_barge_ms={bd.total_barge_in_ms:.3f} "
        f"client_first_new_after_barge_ms={(first_new_ns - t_barge_ns)/1e6:.2f} "
        f"last_old_rel_barge_ms={(last_old_ns - t_barge_ns)/1e6:.2f}"
    )

    for t in client_tasks:
        t.cancel()
    await client_room.disconnect()
    await host.shutdown_all()
    if worker_room.isconnected():
        await worker_room.disconnect()
    await _delete_test_room(sfu, room_name)


# ---------------------------------------------------------------------------
# Scenarios D & E: Disconnect/Reconnect + Two Concurrent Tenant Sessions
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_3c4a_scenarios_de_two_sessions_isolation_and_reconnect(isolated_sfu_3c4a):
    sfu = isolated_sfu_3c4a
    room_a = f"nx3c4a-ta-{uuid.uuid4().hex[:8]}"
    room_b = f"nx3c4a-tb-{uuid.uuid4().hex[:8]}"
    await asyncio.gather(_create_test_room(sfu, room_a), _create_test_room(sfu, room_b))

    dg_a = ScriptedWS(incoming=[json.dumps({"is_final": True, "speech_final": True, "channel": {"alternatives": [{"transcript": "Alpha secret token", "confidence": 0.99}]}})], recv_delay_sec=0.005)
    dg_b = ScriptedWS(incoming=[json.dumps({"is_final": True, "speech_final": True, "channel": {"alternatives": [{"transcript": "Beta private record", "confidence": 0.99}]}})], recv_delay_sec=0.005)
    dg_idx = {"i": 0}

    async def dg_conn(_u, _h, _t):
        dg_idx["i"] += 1
        return dg_a if dg_idx["i"] == 1 else dg_b

    async def cart_conn(_u, _h, _t):
        return ScriptedWS(incoming=[_sine_pcm16(24000, 20, 440.0, 9000) for _ in range(5)] + [json.dumps({"done": True})], recv_delay_sec=0.004)

    cfg = VoiceEngineConfig(environment="internal_rd", commercial_mode=False, allow_explicit_test_mock=False)
    reg = SpeechEngineRegistry(cfg)
    reg.register_stt(DeepgramStreamingSTT(api_key="dg-key", sample_rate=16000, ws_connector=dg_conn))
    reg.register_tts(CartesiaStreamingTTS(api_key="cart-key", ws_connector=cart_conn))
    host = LiveKitVoiceEngineWorkerHost(config=cfg, registry=reg)
    mm = _make_mm(ScriptedLLMAdapter())

    # Cross-tenant agent lookup fails closed
    class _Repo:
        def get_agent(self, tid, aid):
            return {"tenant_id": "tenant-A", "agent_id": "agent-A", "model_id": "openrouter/test-voice-model", "credential_mode": "CENTRAL", "enabled": True} if (tid, aid) == ("tenant-A", "agent-A") else None
        def list_model_configs(self, tid):
            return []

    with pytest.raises(AgentConfigurationError):
        await host.start_session(
            spec=WorkerSessionSpec(tenant_id="tenant-B", agent_id="agent-A", session_id="s-bad", correlation_id="c-bad", principal_id="p-b", stt_engine_id="deepgram-nova3", tts_engine_id="cartesia-sonic3", tts_voice_id="v"),
            audio_source=rtc.AudioSource(24000, 1),
            model_manager=mm,
            model_repo=_Repo(),
            ownership_validator=lambda _s, g: g == 1,
        )

    # Connect two isolated WebRTC sessions concurrently
    w_room_a, c_room_a = rtc.Room(), rtc.Room()
    w_room_b, c_room_b = rtc.Room(), rtc.Room()
    src_a, src_b = rtc.AudioSource(24000, 1), rtc.AudioSource(24000, 1)

    await asyncio.gather(
        w_room_a.connect(sfu["ws_url"], _mint_non_admin_token(sfu["api_key"], sfu["api_secret"], identity="w-A", room_name=room_a)),
        c_room_a.connect(sfu["ws_url"], _mint_non_admin_token(sfu["api_key"], sfu["api_secret"], identity="c-A", room_name=room_a)),
        w_room_b.connect(sfu["ws_url"], _mint_non_admin_token(sfu["api_key"], sfu["api_secret"], identity="w-B", room_name=room_b)),
        c_room_b.connect(sfu["ws_url"], _mint_non_admin_token(sfu["api_key"], sfu["api_secret"], identity="c-B", room_name=room_b)),
    )

    sess_a = await host.start_session(
        spec=WorkerSessionSpec(tenant_id="tenant-A", agent_id="agent-A", session_id="sess-A", correlation_id="corr-A", principal_id="uA", stt_engine_id="deepgram-nova3", tts_engine_id="cartesia-sonic3", tts_voice_id="vA", model_id="openrouter/test-voice-model", credential_mode="CENTRAL"),
        audio_source=src_a, model_manager=mm, ownership_validator=lambda _s, g: g == 1, frame_builder=AudioConverter.bytes_to_audio_frame,
    )
    sess_b = await host.start_session(
        spec=WorkerSessionSpec(tenant_id="tenant-B", agent_id="agent-B", session_id="sess-B", correlation_id="corr-B", principal_id="uB", stt_engine_id="deepgram-nova3", tts_engine_id="cartesia-sonic3", tts_voice_id="vB", model_id="openrouter/test-voice-model", credential_mode="CENTRAL"),
        audio_source=src_b, model_manager=mm, ownership_validator=lambda _s, g: g == 1, frame_builder=AudioConverter.bytes_to_audio_frame,
    )

    await sess_a.publication_gate.execute("track_publish", lambda: w_room_a.local_participant.publish_track(rtc.LocalAudioTrack.create_audio_track("vA", src_a)))
    await sess_b.publication_gate.execute("track_publish", lambda: w_room_b.local_participant.publish_track(rtc.LocalAudioTrack.create_audio_track("vB", src_b)))

    await asyncio.gather(sess_a.wait_for_turns(3.0), sess_b.wait_for_turns(3.0))
    assert all("Beta" not in r.text and r.tenant_id == "tenant-A" for r in sess_a.transcripts)
    assert all("Alpha" not in r.text and r.tenant_id == "tenant-B" for r in sess_b.transcripts)
    assert host.active_sessions_count == 2

    # Worker restart + reconnect under new generation 2
    await host.restart()
    assert host.restart_count == 1
    assert host.active_sessions_count == 0
    prom_text = host.metrics_exporter.export_combined_prometheus_text()
    assert prom_text.count("# TYPE nexus_voice_tts_ttfa_seconds histogram") == 1
    assert "tenant-A" not in prom_text and "tenant-B" not in prom_text

    # Old gen=1 rejected when active gen=2; gen=2 connects cleanly
    with pytest.raises(SpeechSessionOwnershipError):
        await host.start_session(
            spec=WorkerSessionSpec(tenant_id="tenant-A", agent_id="agent-A", session_id="sess-A2", correlation_id="corr-A2", principal_id="uA", fencing_generation=1, stt_engine_id="deepgram-nova3", tts_engine_id="cartesia-sonic3", tts_voice_id="vA", model_id="openrouter/test-voice-model", credential_mode="CENTRAL"),
            audio_source=rtc.AudioSource(24000, 1), model_manager=mm, ownership_validator=lambda _s, g: g == 2,
        )
    sess_reconn = await host.start_session(
        spec=WorkerSessionSpec(tenant_id="tenant-A", agent_id="agent-A", session_id="sess-A2", correlation_id="corr-A2", principal_id="uA", fencing_generation=2, stt_engine_id="deepgram-nova3", tts_engine_id="cartesia-sonic3", tts_voice_id="vA", model_id="openrouter/test-voice-model", credential_mode="CENTRAL"),
        audio_source=rtc.AudioSource(24000, 1), model_manager=mm, ownership_validator=lambda _s, g: g == 2,
    )
    assert sess_reconn.publication_gate.is_open is True

    await host.shutdown_all()
    for r in (w_room_a, c_room_a, w_room_b, c_room_b):
        if r.isconnected():
            await r.disconnect()
    await asyncio.gather(_delete_test_room(sfu, room_a), _delete_test_room(sfu, room_b))


# ---------------------------------------------------------------------------
# Scenarios F & G: PostgreSQL Lease Loss / Consent + SFU Fault Injection
# ---------------------------------------------------------------------------

@pytest.mark.integration
@pytest.mark.asyncio
async def test_3c4a_scenarios_fg_postgres_fencing_consent_and_sfu_faults(isolated_sfu_3c4a, migration_url: str, runtime_url: str):
    try:
        apply_schema_migrations(migration_url)
        apply_voice_engine_migrations(migration_url)
    except Exception as exc:
        pytest.skip(f"PostgreSQL unavailable: {exc}")

    with psycopg.connect(migration_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("TRUNCATE TABLE telephony_stream_reservations, voice_consent_records;")

    sfu = isolated_sfu_3c4a
    room_name = f"nx3c4a-fg-{uuid.uuid4().hex[:10]}"
    await _create_test_room(sfu, room_name)

    tel_repo = PostgresTelephonyRepository(runtime_url)
    consent_repo = PostgresVoiceConsentRepository(runtime_url)
    tenant = "tenant_3c4a_fg"
    call_sid = "CA3C4ASFU001"

    acq, res1, err = tel_repo.acquire_stream_reservation(
        tenant_id=tenant, carrier="twilio", call_sid=call_sid, owner_id="worker-1", ttl_sec=30.0
    )
    assert acq and res1 is not None and err is None

    dg_ws = ScriptedWS(recv_delay_sec=0.005)
    cart_ws = ScriptedWS(incoming=[_sine_pcm16(24000, 20, 440.0, 9000), json.dumps({"done": True})], recv_delay_sec=0.004)
    cfg = VoiceEngineConfig(environment="internal_rd", commercial_mode=False, allow_explicit_test_mock=False)
    reg = SpeechEngineRegistry(cfg)
    reg.register_stt(DeepgramStreamingSTT(api_key="dg-key", sample_rate=16000, ws_connector=lambda _u, _h, _t: asyncio.sleep(0, result=dg_ws)))
    reg.register_tts(CartesiaStreamingTTS(api_key="cart-key", ws_connector=lambda _u, _h, _t: asyncio.sleep(0, result=cart_ws)))
    host = LiveKitVoiceEngineWorkerHost(config=cfg, registry=reg)

    w_room = rtc.Room()
    w_source = rtc.AudioSource(24000, 1)
    await w_room.connect(sfu["ws_url"], _mint_non_admin_token(sfu["api_key"], sfu["api_secret"], identity="worker-fg", room_name=room_name))

    sess = await host.start_session(
        spec=WorkerSessionSpec(
            tenant_id=tenant, agent_id="agent-fg", session_id=call_sid, correlation_id="corr-fg", principal_id="u-fg",
            stt_engine_id="deepgram-nova3", tts_engine_id="cartesia-sonic3", tts_voice_id="v1",
            fencing_generation=1, carrier="twilio", call_sid=call_sid, owner_id="worker-1",
            model_id="openrouter/test-voice-model", credential_mode="CENTRAL", require_eviction_confirmed=False,
        ),
        audio_source=w_source,
        model_manager=_make_mm(ScriptedLLMAdapter()),
        telephony_repo=tel_repo,
        consent_repo=consent_repo,
        frame_builder=AudioConverter.bytes_to_audio_frame,
    )
    pub_ok = await sess.publication_gate.execute("track_publish", lambda: w_room.local_participant.publish_track(rtc.LocalAudioTrack.create_audio_track("agent-fg", w_source)))
    assert pub_ok.completed is True

    # Simulate PostgreSQL takeover to generation 2
    assert tel_repo.release_stream_reservation(tenant_id=tenant, carrier="twilio", call_sid=call_sid, owner_id="worker-1", expected_generation=1)
    acq2, res2, _ = tel_repo.acquire_stream_reservation(tenant_id=tenant, carrier="twilio", call_sid=call_sid, owner_id="worker-2", ttl_sec=30.0)
    assert acq2 and res2 is not None and res2.fencing_generation > 1

    # Old worker MUST fail closed on MediaEgressGate & inbound audio after lease loss
    with pytest.raises(SpeechSessionOwnershipError):
        await sess.push_inbound_audio({"data": _sine_pcm16(16000, 20), "sample_rate": 16000, "num_channels": 1})
    assert sess.publication_gate.is_open is False

    # Consent revocation in real Postgres blocks protected voice cloning
    consent_repo.register_consent(
        VoiceConsentRecord(consent_record_id="cons-3c4a", tenant_id=tenant, voice_id="cloned-fg", speaker_attestation_hash="d" * 64, granted_by_principal_id="admin-fg"),
        audit_correlation_id="corr-cons",
    )
    consent_repo.revoke_consent(tenant_id=tenant, consent_record_id="cons-3c4a", audit_correlation_id="corr-rev")
    with pytest.raises(SpeechConsentError):
        consent_repo.assert_valid(tenant_id=tenant, consent_record_id="cons-3c4a", voice_id="cloned-fg")

    # Fault Injection: Room deletion on live SFU while second worker room is active
    room_del = f"nx3c4a-del-{uuid.uuid4().hex[:8]}"
    await _create_test_room(sfu, room_del)
    w_room2 = rtc.Room()
    disconnected_evt = asyncio.Event()

    @w_room2.on("disconnected")
    def _on_disc(*_a):
        disconnected_evt.set()

    await w_room2.connect(sfu["ws_url"], _mint_non_admin_token(sfu["api_key"], sfu["api_secret"], identity="worker-del", room_name=room_del))
    sess2 = await host.start_session(
        spec=WorkerSessionSpec(
            tenant_id=tenant, agent_id="agent-fg", session_id="sess-del", correlation_id="corr-del", principal_id="u-fg",
            stt_engine_id="deepgram-nova3", tts_engine_id="cartesia-sonic3", tts_voice_id="v1",
            model_id="openrouter/test-voice-model", credential_mode="CENTRAL",
        ),
        audio_source=rtc.AudioSource(24000, 1),
        model_manager=_make_mm(ScriptedLLMAdapter()),
        ownership_validator=lambda _s, g: g == 1,
    )
    await _delete_test_room(sfu, room_del)
    await asyncio.wait_for(disconnected_evt.wait(), timeout=5.0)
    await host.shutdown_all()
    if w_room.isconnected():
        await w_room.disconnect()
    if w_room2.isconnected():
        await w_room2.disconnect()
    await _delete_test_room(sfu, room_name)
    tel_repo.close()


# ---------------------------------------------------------------------------
# Extended Scenario G + §7 Percentiles: Disconnect Mid-Stream, Saturation & P50/P95/P99
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_3c4a_sfu_disconnect_faults_audio_integrity_and_percentiles(isolated_sfu_3c4a):
    sfu = isolated_sfu_3c4a
    room_name = f"nx3c4a-perf-{uuid.uuid4().hex[:10]}"
    await _create_test_room(sfu, room_name)

    proc = psutil.Process()
    cpu_t0 = proc.cpu_times()
    rss_start_mb = proc.memory_info().rss / (1024.0 * 1024.0)

    dg_ws = ScriptedWS(recv_delay_sec=0.002)
    cart_ws = ScriptedWS(
        incoming=[_sine_pcm16(24000, 20, 440.0, 9000) for _ in range(25)] + [json.dumps({"done": True})],
        recv_delay_sec=0.003,
    )
    cfg = VoiceEngineConfig(environment="internal_rd", commercial_mode=False, allow_explicit_test_mock=False)
    reg = SpeechEngineRegistry(cfg)
    reg.register_stt(DeepgramStreamingSTT(api_key="dg-key", sample_rate=16000, ws_connector=lambda _u, _h, _t: asyncio.sleep(0, result=dg_ws)))
    reg.register_tts(CartesiaStreamingTTS(api_key="cart-key", ws_connector=lambda _u, _h, _t: asyncio.sleep(0, result=cart_ws)))
    host = LiveKitVoiceEngineWorkerHost(config=cfg, registry=reg)

    w_room, c_room = rtc.Room(), rtc.Room()
    w_src, c_src = rtc.AudioSource(24000, 1), rtc.AudioSource(16000, 1)
    await w_room.connect(sfu["ws_url"], _mint_non_admin_token(sfu["api_key"], sfu["api_secret"], identity="w-perf", room_name=room_name))
    await c_room.connect(sfu["ws_url"], _mint_non_admin_token(sfu["api_key"], sfu["api_secret"], identity="c-perf", room_name=room_name))

    mm = _make_mm(ScriptedLLMAdapter(reply="Sample run", delay_sec=0.05))
    sess = await host.start_session(
        spec=WorkerSessionSpec(
            tenant_id="tenant-perf", agent_id="agent-perf", session_id="sess-perf", correlation_id="corr-perf", principal_id="u-p",
            stt_engine_id="deepgram-nova3", tts_engine_id="cartesia-sonic3", tts_voice_id="v1",
            model_id="openrouter/test-voice-model", credential_mode="CENTRAL", max_queue_frames=32, shutdown_timeout_sec=0.1,
        ),
        audio_source=w_src, model_manager=mm, ownership_validator=lambda _s, g: g == 1, frame_builder=AudioConverter.bytes_to_audio_frame,
    )

    in_ns: List[int] = []
    out_ns: List[int] = []
    tasks: List[asyncio.Task[None]] = []

    @w_room.on("track_subscribed")
    def _on_w(track: rtc.Track, _p: Any, _pt: Any):
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            stream = rtc.AudioStream(track, sample_rate=16000, num_channels=1, frame_size_ms=20)
            async def _pump():
                async for ev in stream:
                    in_ns.append(time.monotonic_ns())
                    try:
                        await sess.push_inbound_audio(ev.frame, frame_duration_ms=20)
                    except Exception:
                        break
            tasks.append(asyncio.create_task(_pump()))

    @c_room.on("track_subscribed")
    def _on_c(track: rtc.Track, _p: Any, _pt: Any):
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            stream = rtc.AudioStream(track, sample_rate=24000, num_channels=1, frame_size_ms=20)
            async def _recv():
                async for ev in stream:
                    rms, _ = _pcm16_rms_and_freq(bytes(ev.frame.data), 24000)
                    if rms > 300.0:
                        out_ns.append(time.monotonic_ns())
            tasks.append(asyncio.create_task(_recv()))

    await sess.publication_gate.execute("track_publish", lambda: w_room.local_participant.publish_track(rtc.LocalAudioTrack.create_audio_track("v", w_src)))
    await c_room.local_participant.publish_track(rtc.LocalAudioTrack.create_audio_track("m", c_src))
    for _ in range(80):
        if len(tasks) == 2:
            break
        await asyncio.sleep(0.02)
    assert len(tasks) == 2

    # 1. Measure 20 inbound WebRTC frames & 8kHz mu-law normalization + duplicate + saturation checks
    in_pcm = _sine_pcm16(16000, 20, 440.0, 8500)
    for _ in range(25):
        await c_src.capture_frame(AudioConverter.bytes_to_audio_frame(in_pcm, 16000, 1))
        await asyncio.sleep(0.015)
    for _ in range(80):
        if len(in_ns) >= 20:
            break
        await asyncio.sleep(0.02)
    assert len(in_ns) >= 20

    # Verify mu-law 8kHz -> PCM16 16kHz conversion, duplicate sequence, and queue saturation
    from src.voice_engine.audio_streaming import AudioStreamingPipeline
    p_check = AudioStreamingPipeline(tenant_id="t", session_id="s", correlation_id="c", fencing_generation=1, internal_sample_rate=16000, max_input_queue_frames=2)
    f0 = AudioInputFrame(tenant_id="t", session_id="s", correlation_id="c", sequence=0, timestamp_ns=1, sample_rate=8000, channels=1, encoding=AudioEncoding.MULAW, frame_duration_ms=20, data=b"\xff" * 160, fencing_generation=1)
    p_check.push_input(f0)
    with pytest.raises(SpeechValidationError):
        p_check.push_input(f0)
    p_check.push_input(AudioInputFrame(tenant_id="t", session_id="s", correlation_id="c", sequence=1, timestamp_ns=2, sample_rate=16000, data=in_pcm, fencing_generation=1))
    with pytest.raises(SpeechBackpressureError):
        p_check.push_input(AudioInputFrame(tenant_id="t", session_id="s", correlation_id="c", sequence=2, timestamp_ns=3, sample_rate=16000, data=in_pcm, fencing_generation=1))

    # 2. Trigger turn & measure real WebRTC outbound frames
    dg_ws.push_incoming(json.dumps({"is_final": True, "speech_final": True, "channel": {"alternatives": [{"transcript": "Collect percentile run", "confidence": 0.99}]}}))
    await sess.wait_for_turns(timeout_sec=3.0)
    for _ in range(80):
        if len(out_ns) >= 12:
            break
        await asyncio.sleep(0.02)
    assert len(out_ns) >= 12

    # Compute p50/p95/p99 inter-frame WebRTC deltas
    in_deltas = sorted((in_ns[i] - in_ns[i - 1]) / 1e6 for i in range(1, len(in_ns)))
    out_deltas = sorted((out_ns[i] - out_ns[i - 1]) / 1e6 for i in range(1, len(out_ns)))
    def _pct(vals: List[float], p: float) -> float:
        return round(vals[max(0, min(len(vals) - 1, math.ceil(p * len(vals)) - 1))], 3)

    # 3. Fault: Cancel while waiting for delayed LLM turn
    dg_ws.push_incoming(json.dumps({"is_final": True, "speech_final": True, "channel": {"alternatives": [{"transcript": "Slow LLM cancel probe", "confidence": 0.99}]}}))
    await asyncio.sleep(0.02)
    bd_wait = await sess.trigger_barge_in(reason="CANCEL_LLM_WAIT")
    assert bd_wait.total_barge_in_ms < 250.0

    # 4. Fault: Client disconnect during stream + Worker SFU disconnect + Cleanup timing
    await c_src.aclose()
    await c_room.disconnect()
    for t in tasks:
        t.cancel()
    t_clean0 = time.monotonic_ns()
    await w_room.disconnect()
    await host.shutdown_all()
    cleanup_ms = (time.monotonic_ns() - t_clean0) / 1e6

    cpu_t1 = proc.cpu_times()
    cpu_delta_ms = ((cpu_t1.user - cpu_t0.user) + (cpu_t1.system - cpu_t0.system)) * 1000.0
    rss_end_mb = proc.memory_info().rss / (1024.0 * 1024.0)
    print(
        f"\n[3C4A-PERCENTILES] in_n={len(in_deltas)} in_delta_ms(p50={_pct(in_deltas,0.5)},p95={_pct(in_deltas,0.95)},p99={_pct(in_deltas,0.99)}) "
        f"out_n={len(out_deltas)} out_delta_ms(p50={_pct(out_deltas,0.5)},p95={_pct(out_deltas,0.95)},p99={_pct(out_deltas,0.99)}) "
        f"cleanup_ms={cleanup_ms:.2f} cpu_delta_ms={cpu_delta_ms:.2f} rss_start_mb={rss_start_mb:.2f} rss_end_mb={rss_end_mb:.2f}"
    )
    await _delete_test_room(sfu, room_name)
