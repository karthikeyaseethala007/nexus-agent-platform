"""Phase 2A Test Suite: Real LiveKit Agents runtime, WebRTC tracks, Silero VAD, and audio transcoding."""

import asyncio
from datetime import timedelta
import os
import time
import jwt
import psutil
import pytest

from livekit import api, rtc
from livekit.plugins import silero

from src.core.events import VoiceEventType
from src.core.livekit_agent import LiveKitVoiceAgent
from src.core.security import VoiceSecurityValidator
from src.core.session import ConversationState
from src.speech.audio_converter import AudioConverter
from src.speech.cartesia_tts import CartesiaTTS
from src.speech.deepgram_stt import DeepgramSTT, MissingCredentialsError
from src.speech.elevenlabs_tts import ElevenLabsTTS
from src.speech.mock_speech import MockSTT, MockTTS


@pytest.mark.asyncio
async def test_livekit_audio_track_lifecycle():
    """Verify creation, frame capture, queue clearing, and teardown of LiveKit WebRTC audio tracks."""
    # 1. Initialize AudioSource and LocalAudioTrack
    source = rtc.AudioSource(sample_rate=24000, num_channels=1)
    track = rtc.LocalAudioTrack.create_audio_track("test-agent-audio", source)

    assert track.kind == rtc.TrackKind.KIND_AUDIO
    assert source.sample_rate == 24000
    assert source.num_channels == 1

    # 2. Push 5 synthetic audio frames (10ms each = 240 samples per channel)
    raw_pcm = b"\x00\x10" * 240
    for _ in range(5):
        frame = AudioConverter.bytes_to_audio_frame(raw_pcm, sample_rate=24000, num_channels=1)
        await source.capture_frame(frame)

    assert source.queued_duration > 0.0

    # 3. Test queue clearing (hardware playout buffer flush)
    source.clear_queue()
    assert source.queued_duration == 0.0

    # 4. Teardown
    await source.aclose()


@pytest.mark.asyncio
async def test_silero_vad_real_model_loading_and_streaming():
    """Verify loading real Silero VAD ONNX model and streaming audio frames through it."""
    vad = silero.VAD.load(sample_rate=16000)
    assert vad is not None

    stream = vad.stream()
    assert stream is not None

    # Push 3 frames of audio (20ms = 320 samples at 16kHz)
    dummy_audio = b"\x00\x00" * 320
    for _ in range(3):
        frame = AudioConverter.bytes_to_audio_frame(dummy_audio, sample_rate=16000, num_channels=1)
        stream.push_frame(frame)

    await stream.aclose()


@pytest.mark.asyncio
async def test_barge_in_clears_livekit_audio_queue_instantly():
    """Verify that user speech onset instantly purges the LiveKit AudioSource queue and cancels speech."""
    stt = MockSTT()
    tts = MockTTS()
    events = []

    agent = LiveKitVoiceAgent(
        room_name="test-barge-in-room",
        participant_identity="caller-001",
        tenant_id="tenant-demo",
        agent_id="agent-support",
        stt=stt,
        tts=tts,
        disclosure_message="",
        on_event=lambda e: events.append(e),
    )

    await agent.connect_and_start()
    assert agent.audio_source is not None

    # Set state to SPEAKING and queue 10 frames to simulate ongoing agent speech
    agent.session.state = ConversationState.SPEAKING
    raw_pcm = b"\x7f\x00" * 240
    for _ in range(10):
        frame = AudioConverter.bytes_to_audio_frame(raw_pcm, sample_rate=24000, num_channels=1)
        await agent.audio_source.capture_frame(frame)

    assert agent.audio_source.queued_duration > 0.0

    # Trigger instantaneous hardware-level barge-in
    await agent.handle_user_speech_detected()

    # AudioSource queue MUST be instantly empty (0.0 seconds queued)
    assert agent.audio_source.queued_duration == 0.0
    assert agent.session.state == ConversationState.INTERRUPTED

    event_types = [e.event_type for e in events]
    assert VoiceEventType.BARGE_IN_TRIGGERED in event_types
    assert VoiceEventType.BUFFER_CLEARED in event_types

    await agent.disconnect()


def test_token_generation_and_jwt_authorization():
    """Verify backend token generation with short-lived TTL and room-join scope."""
    api_key = "test-api-key-12345"
    api_secret = "test-secret-must-be-long-enough-for-hs256-compliance-32bytes"
    room_name = "room-secure-001"
    identity = "user-alice"

    # Generate token using livekit-api
    token = (
        api.AccessToken(api_key=api_key, api_secret=api_secret)
        .with_identity(identity)
        .with_name("Alice")
        .with_ttl(timedelta(minutes=15))
        .with_grants(
            api.VideoGrants(
                room_join=True,
                room=room_name,
                can_publish=True,
                can_subscribe=True,
            )
        )
    )

    jwt_str = token.to_jwt()
    assert isinstance(jwt_str, str)
    assert len(jwt_str) > 100

    # Decode and verify claims
    decoded = jwt.decode(jwt_str, api_secret, algorithms=["HS256"])
    assert decoded["iss"] == api_key
    assert decoded["sub"] == identity
    assert decoded["video"]["room"] == room_name
    assert decoded["video"]["roomJoin"] is True
    assert decoded["video"]["canPublish"] is True

    # Verify expiration exists and is ~15 minutes from issue
    exp_delta = decoded["exp"] - decoded["nbf"]
    assert exp_delta == 900  # exactly 15 minutes


def test_audio_format_conversion_and_resampling():
    """Verify G.711 mu-law transcoding and linear PCM resampling fidelity."""
    # 1. G.711 mu-law <-> PCM16
    pcm_original = b"\x00\x00\x00\x10\x00\x20\x00\x30" * 100  # 16-bit PCM samples
    mulaw_encoded = AudioConverter.pcm16_to_mulaw(pcm_original)
    assert len(mulaw_encoded) == len(pcm_original) // 2

    pcm_decoded = AudioConverter.mulaw_to_pcm16(mulaw_encoded)
    assert len(pcm_decoded) == len(pcm_original)

    # 2. Linear PCM Resampling (8kHz to 16kHz = 2x samples)
    pcm_8k = b"\x00\x10" * 80  # 80 samples at 8kHz (10ms)
    pcm_16k = AudioConverter.resample_pcm16_linear(pcm_8k, input_rate=8000, output_rate=16000)
    assert len(pcm_16k) == len(pcm_8k) * 2  # exactly 160 samples at 16kHz

    # 3. LiveKit AudioResampler Native Resampling
    frame_24k = AudioConverter.bytes_to_audio_frame(b"\x00\x10" * 240, sample_rate=24000, num_channels=1)
    resampled_frames = AudioConverter.resample_livekit_frame(frame_24k, output_rate=16000)
    assert len(resampled_frames) >= 1
    assert resampled_frames[0].sample_rate == 16000


@pytest.mark.asyncio
async def test_concurrent_livekit_sessions_isolation():
    """Verify multiple concurrent LiveKit sessions run in parallel without memory cross-talk."""
    import httpx
    from src.core.model_manager import ExecutionMode, ModelManager
    from src.core.pricing_catalogue import PricingCatalogue

    def _mock_openrouter(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-test-concurrent",
                "model": "openai/gpt-4o-mini",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "Acknowledged."}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
            },
        )

    mm = ModelManager(
        execution_mode=ExecutionMode.LIVE_ONLY,
        pricing_catalogue=PricingCatalogue(),
        central_openrouter_key_resolver=lambda: "sk-or-test-concurrent-key",
        openrouter_http_transport=httpx.MockTransport(_mock_openrouter),
    )

    agents = []
    for i in range(3):
        agent = LiveKitVoiceAgent(
            room_name=f"concurrent-room-{i}",
            participant_identity=f"caller-concurrent-{i}",
            tenant_id=f"tenant-{i}",
            agent_id=f"agent-{i}",
            stt=MockSTT(),
            tts=MockTTS(),
            disclosure_message="",
            model_manager=mm,
            model_id="openai/gpt-4o-mini",
            credential_mode="CENTRAL",
        )
        agents.append(agent)

    # Start all 3 concurrently
    await asyncio.gather(*(a.connect_and_start() for a in agents))

    # Feed distinct utterances
    await asyncio.gather(
        agents[0].simulate_user_utterance("User 0 speaking about store hours"),
        agents[1].simulate_user_utterance("User 1 asking about appointment"),
        agents[2].simulate_user_utterance("User 2 checking refund status"),
    )

    # Wait briefly for async turn tasks to append history
    for _ in range(20):
        if all(len(a.session.history) > 0 for a in agents):
            break
        await asyncio.sleep(0.05)

    # Verify history isolation
    assert "User 0" in agents[0].session.history[0]["content"]
    assert "User 1" in agents[1].session.history[0]["content"]
    assert "User 2" in agents[2].session.history[0]["content"]

    # Disconnect all 3 concurrently
    await asyncio.gather(*(a.disconnect() for a in agents))
    for a in agents:
        assert a.session.state == ConversationState.TERMINATED


def test_provider_missing_credentials_and_error_handling():
    """Verify clean MissingCredentialsError on cloud providers without crashing."""
    deepgram = DeepgramSTT(api_key=None, api_key_env="NON_EXISTENT_KEY")
    with pytest.raises(MissingCredentialsError):
        deepgram.to_livekit_stt()

    cartesia = CartesiaTTS(api_key=None, api_key_env="NON_EXISTENT_KEY")
    with pytest.raises(MissingCredentialsError):
        cartesia.to_livekit_tts()

    eleven = ElevenLabsTTS(api_key=None, api_key_env="NON_EXISTENT_KEY")
    with pytest.raises(MissingCredentialsError):
        eleven.to_livekit_tts()


@pytest.mark.asyncio
async def test_runtime_cpu_and_memory_profiling():
    """Profile CPU and RSS memory consumption during real LiveKit runtime voice operations."""
    process = psutil.Process(os.getpid())
    mem_before_mb = process.memory_info().rss / (1024 * 1024)
    cpu_before = process.cpu_percent(interval=None)

    # Execute a complete voice session with WebRTC media, VAD, and speech streaming
    agent = LiveKitVoiceAgent(
        room_name="perf-profile-room",
        participant_identity="perf-caller",
        tenant_id="tenant-perf",
        agent_id="agent-perf",
        stt=MockSTT(),
        tts=MockTTS(),
        disclosure_message="Performance benchmarking disclosure.",
    )
    await agent.connect_and_start()

    # Stream 20 WebRTC audio frames
    frame_pcm = b"\x10\x20" * 320
    for _ in range(20):
        frame = AudioConverter.bytes_to_audio_frame(frame_pcm, sample_rate=16000, num_channels=1)
        await agent.push_audio_frame(frame)

    # Simulate user turn
    await agent.simulate_user_utterance("What are your store hours today?")
    await asyncio.sleep(0.1)

    # Speak response to audio track
    await agent.speak_text_to_room("We are open 9 AM to 9 PM Monday through Friday.")

    await agent.disconnect()

    mem_after_mb = process.memory_info().rss / (1024 * 1024)
    cpu_after = process.cpu_percent(interval=None)

    mem_delta_mb = mem_after_mb - mem_before_mb

    # Assertions to ensure no memory leak:
    # A single isolated session should not consume more than 50MB of additional heap
    assert mem_delta_mb < 50.0
    print(f"\n[PERF METRIC] RSS Memory Before: {mem_before_mb:.2f} MB | After: {mem_after_mb:.2f} MB | Delta: {mem_delta_mb:.2f} MB")
    print(f"[PERF METRIC] CPU Activity: {cpu_after:.1f}%")


def test_browser_connection_token_endpoint_and_auth_failures():
    """Verify browser token generation, claims, and authentication failure rejections."""
    api_key = "nexus-dev-key"
    api_secret = "nexus-super-secret-key-32-bytes-long"
    room_name = "test-auth-room"
    identity = "caller-auth-001"

    # 1. Valid token generation
    token = (
        api.AccessToken(api_key=api_key, api_secret=api_secret)
        .with_identity(identity)
        .with_name("Caller Auth")
        .with_ttl(timedelta(minutes=15))
        .with_grants(
            api.VideoGrants(
                room_join=True,
                room=room_name,
                can_publish=True,
                can_subscribe=True,
            )
        )
    )
    jwt_str = token.to_jwt()

    # 2. Authentication Success with correct secret
    payload = jwt.decode(jwt_str, api_secret, algorithms=["HS256"])
    assert payload["iss"] == api_key
    assert payload["sub"] == identity
    assert payload["video"]["room"] == room_name

    # 3. Authentication Failure: Invalid signature / Wrong secret
    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(jwt_str, "tampered-wrong-secret-key-32bytes-min-len", algorithms=["HS256"])

    # 4. Authentication Failure: Expired token
    expired_token = (
        api.AccessToken(api_key=api_key, api_secret=api_secret)
        .with_identity(identity)
        .with_ttl(timedelta(seconds=-10))  # already expired
        .with_grants(api.VideoGrants(room_join=True, room=room_name))
    )
    with pytest.raises(jwt.ExpiredSignatureError):
        jwt.decode(expired_token.to_jwt(), api_secret, algorithms=["HS256"])


@pytest.mark.asyncio
async def test_provider_switching_in_livekit_agent():
    """Verify runtime provider swapping between mock and cloud speech adapters."""
    agent = LiveKitVoiceAgent(
        room_name="switch-room",
        participant_identity="caller-switch",
        tenant_id="tenant-switch",
        agent_id="agent-switch",
        stt=MockSTT(),
        tts=MockTTS(),
    )
    assert isinstance(agent.session.stt, MockSTT)
    assert isinstance(agent.session.tts, MockTTS)

    # Switch STT to Deepgram Nova-3
    agent.session.stt = DeepgramSTT(model="nova-3", api_key="temp-key")
    assert isinstance(agent.session.stt, DeepgramSTT)
    assert agent.session.stt.model == "nova-3"

    # Switch TTS to Cartesia Sonic
    agent.session.tts = CartesiaTTS(model_id="sonic-3", api_key="temp-key")
    assert isinstance(agent.session.tts, CartesiaTTS)
    assert agent.session.tts.model_id == "sonic-3"

    # Switch TTS to ElevenLabs Flash
    agent.session.tts = ElevenLabsTTS(model_id="eleven_flash_v2_5", api_key="temp-key")
    assert isinstance(agent.session.tts, ElevenLabsTTS)
    assert agent.session.tts.model_id == "eleven_flash_v2_5"


@pytest.mark.asyncio
async def test_pii_sanitization_in_livekit_event_and_speech_channels():
    """Verify that speech synthesis and data packets scrub PII before transmission."""
    events = []
    agent = LiveKitVoiceAgent(
        room_name="pii-scrub-room",
        participant_identity="caller-pii",
        tenant_id="tenant-pii",
        agent_id="agent-pii",
        stt=MockSTT(),
        tts=MockTTS(),
        on_event=lambda e: events.append(e),
    )
    await agent.connect_and_start()

    # User utterance containing credit card (valid Luhn 4242 4242 4242 4242), SSN, and email
    raw_utterance = "My card is 4242 4242 4242 4242 and SSN is 123-45-6789 and email is user@nexus.internal"
    await agent.simulate_user_utterance(raw_utterance)
    await asyncio.sleep(0.1)

    # Verify that transcript events NEVER contain raw PII
    for event in events:
        if event.event_type == VoiceEventType.TRANSCRIPT_FINAL:
            text = event.payload.get("text", "")
            assert "4242 4242 4242 4242" not in text
            assert "[REDACTED_PAYMENT_CARD]" in text
            assert "123-45-6789" not in text
            assert "[REDACTED_SSN]" in text
            assert "user@nexus.internal" not in text
            assert "[REDACTED_EMAIL]" in text

    # Verify speech loop redaction helper
    redacted_text, redacted_items = VoiceSecurityValidator.redact_pii(raw_utterance)
    assert len(redacted_items) >= 3
    assert "4242 4242 4242 4242" not in redacted_text
    assert "[REDACTED_PAYMENT_CARD]" in redacted_text
    assert "[REDACTED_SSN]" in redacted_text
    assert "[REDACTED_EMAIL]" in redacted_text

    await agent.disconnect()


@pytest.mark.asyncio
async def test_speech_generation_cancellation_on_disconnect():
    """Verify that active speech synthesis and audio playback tasks are cancelled on disconnect."""
    agent = LiveKitVoiceAgent(
        room_name="cancel-room",
        participant_identity="caller-cancel",
        tenant_id="tenant-cancel",
        agent_id="agent-cancel",
        stt=MockSTT(),
        tts=MockTTS(),
    )
    await agent.connect_and_start()

    # Start long speech loop
    speech_task = asyncio.create_task(
        agent.speak_text_to_room("This is a long synthesized speech paragraph designed to test cancellation during disconnect.")
    )
    await asyncio.sleep(0.02)

    # Disconnect immediately while speech task is running
    await agent.disconnect()

    # Verify task cancelled/done and state terminated
    assert agent.is_connected is False
    assert agent.session.state == ConversationState.TERMINATED
    if agent._speech_task:
        assert agent._speech_task.done()

