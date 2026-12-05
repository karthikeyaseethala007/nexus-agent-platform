"""Independent verification test suite for Phase 2A LiveKit browser voice implementation."""

import asyncio
import io
import json
import math
import struct
import time
from datetime import timedelta
import jwt
import pytest

from livekit import api, rtc
from livekit.agents.vad import VADEventType
from livekit.plugins import silero

from fastapi.testclient import TestClient

from src.core.auth import (
    DEFAULT_OIDC_AUDIENCE,
    InMemoryJTIRevocationStore,
    PrincipalAuthenticator,
)
from src.core.events import VoiceEventType
from src.core.livekit_agent import LiveKitVoiceAgent
from src.core.security import VoiceSecurityValidator
from src.core.session import ConversationState
from src.speech.audio_converter import AudioConverter
from src.speech.base import BaseSTT, BaseTTS
from src.speech.cartesia_tts import CartesiaTTS
from src.speech.deepgram_stt import DeepgramSTT
from src.speech.elevenlabs_tts import ElevenLabsTTS
from src.speech.mock_speech import MockSTT, MockTTS
from src.web.server import ControlPlaneDependencies, create_control_plane_app


def _mint_voice_jwt(signing_key: str, tenant_id: str = "tenant-demo", sub: str = "caller-alice") -> str:
    now = time.time()
    return jwt.encode(
        {
            "sub": sub,
            "tenant_id": tenant_id,
            "permissions": ["voice:session:create"],
            "roles": ["caller"],
            "iat": int(now),
            "nbf": int(now),
            "exp": int(now + 300),
            "jti": f"jti-{int(now * 1000)}-{sub}",
            "iss": "nexus-test-issuer",
            "aud": DEFAULT_OIDC_AUDIENCE,
        },
        signing_key,
        algorithm="HS256",
    )


def test_token_endpoint_security_and_authorization(monkeypatch):
    """Verify FastAPI /api/token JWT authorization, secret requirements, prefix controls, and validation."""
    signing_key = "phase3b2_voice_token_test_signing_key_min_32b!"
    monkeypatch.setenv("LIVEKIT_API_KEY", "devkey")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "devsecret_32bytes_min_key_for_hs256_compliance!")
    monkeypatch.setenv("LIVEKIT_URL", "ws://127.0.0.1:7880")

    auth = PrincipalAuthenticator(
        signing_key=signing_key,
        issuer="nexus-test-issuer",
        audience=DEFAULT_OIDC_AUDIENCE,
        revocation_store=InMemoryJTIRevocationStore(),
    )
    app = create_control_plane_app(ControlPlaneDependencies(authenticator=auth))
    client = TestClient(app)

    valid_jwt = _mint_voice_jwt(signing_key, tenant_id="tenant-demo", sub="caller-alice")

    # 1. Missing LiveKit credentials returns 500
    monkeypatch.delenv("LIVEKIT_API_SECRET")
    resp_no_secret = client.get(
        "/api/token?room=nexus-voice-tenant-demo-room1",
        headers={"Authorization": f"Bearer {valid_jwt}"},
    )
    assert resp_no_secret.status_code == 500
    assert "LiveKit credentials not configured" in resp_no_secret.json()["detail"]["message"]

    monkeypatch.setenv("LIVEKIT_API_SECRET", "devsecret_32bytes_min_key_for_hs256_compliance!")

    # 2. Unauthenticated request returns 401
    resp_unauth = client.get("/api/token?room=nexus-voice-tenant-demo-room1")
    assert resp_unauth.status_code == 401

    # 2b. Shared static dev token is rejected (never accepted as auth)
    monkeypatch.setenv("NEXUS_DEV_AUTH_TOKEN", "nexus-dev-authorized-token-2026")
    resp_dev = client.get(
        "/api/token?room=nexus-voice-tenant-demo-room1",
        headers={"Authorization": "Bearer nexus-dev-authorized-token-2026"},
    )
    assert resp_dev.status_code == 401

    # 3. Query-parameter authentication attempt is rejected with 401
    resp_query = client.get(f"/api/token?room=nexus-voice-tenant-demo-room1&auth_token={valid_jwt}")
    assert resp_query.status_code == 401
    assert "Query-parameter authentication is disabled" in resp_query.json()["detail"]["message"]

    # 4. Cross-tenant / unauthorized room prefix returns 403
    resp_bad_room = client.get(
        "/api/token?room=nexus-voice-other-tenant-room1",
        headers={"Authorization": f"Bearer {valid_jwt}"},
    )
    assert resp_bad_room.status_code == 403

    # 5. Invalid room name format returns 400
    resp_invalid_room = client.get(
        "/api/token?room=../../etc/passwd",
        headers={"Authorization": f"Bearer {valid_jwt}"},
    )
    assert resp_invalid_room.status_code == 400

    # 6. Invalid identity format returns 400
    resp_invalid_id = client.get(
        "/api/token?room=nexus-voice-tenant-demo-101&identity=admin/root",
        headers={"Authorization": f"Bearer {valid_jwt}"},
    )
    assert resp_invalid_id.status_code == 400

    # 7. Valid authorized request with tenant-scoped room returns 200 with 300s TTL
    resp_ok = client.get(
        "/api/token?room=nexus-voice-tenant-demo-101&identity=caller-alice",
        headers={"Authorization": f"Bearer {valid_jwt}"},
    )
    assert resp_ok.status_code == 200
    data = resp_ok.json()
    assert data["status"] == "success"
    assert data["room"] == "nexus-voice-tenant-demo-101"
    assert data["identity"] == "caller-alice"
    assert data["tenant_id"] == "tenant-demo"
    assert data["expires_in_seconds"] == 300


@pytest.mark.asyncio
async def test_empirical_barge_in_and_queue_clearing_latency():
    """Rigorously measures clear_queue() and handle_user_speech_detected() execution latency."""
    agent = LiveKitVoiceAgent(
        room_name="perf-verification-room",
        participant_identity="perf-caller",
        tenant_id="tenant-perf",
        agent_id="agent-perf",
        stt=MockSTT(),
        tts=MockTTS(),
        disclosure_message="",
    )
    await agent.connect_and_start()

    # Pre-populate audio queue
    raw_pcm = b"\x7f\x00" * 240
    clear_latencies_ms = []

    for _ in range(30):
        agent.session.state = ConversationState.SPEAKING
        for _ in range(10):
            frame = AudioConverter.bytes_to_audio_frame(raw_pcm, sample_rate=24000, num_channels=1)
            await agent.audio_source.capture_frame(frame)
        
        assert agent.audio_source.queued_duration > 0.0

        t0 = time.perf_counter()
        await agent.handle_user_speech_detected()
        t1 = time.perf_counter()

        elapsed_ms = (t1 - t0) * 1000.0
        clear_latencies_ms.append(elapsed_ms)

        # Queue MUST be completely empty immediately
        assert agent.audio_source.queued_duration == 0.0
        assert agent.session.state == ConversationState.INTERRUPTED

    await agent.disconnect()

    min_lat = min(clear_latencies_ms)
    max_lat = max(clear_latencies_ms)
    mean_lat = sum(clear_latencies_ms) / len(clear_latencies_ms)

    # Documented verification: clear_queue() executes in under 1.0 ms (empirically < 0.05 ms on ARM64)
    assert max_lat < 1.0, f"Max queue clear latency was {max_lat:.4f} ms, expected < 1.0 ms"
    print(f"\n[EMPIRICAL LATENCY] Barge-In Playout Flush - Min: {min_lat:.4f}ms, Mean: {mean_lat:.4f}ms, Max: {max_lat:.4f}ms")


def test_token_security_cross_room_prevention():
    """Verify cryptographic isolation: token for Room A cannot access Room B."""
    api_key = "nexus-api-key"
    api_secret = "nexus-secret-must-be-at-least-32-bytes-long!"

    token_a = (
        api.AccessToken(api_key=api_key, api_secret=api_secret)
        .with_identity("user-alice")
        .with_name("Alice")
        .with_ttl(timedelta(minutes=15))
        .with_grants(api.VideoGrants(room_join=True, room="room-alice"))
    ).to_jwt()

    token_b = (
        api.AccessToken(api_key=api_key, api_secret=api_secret)
        .with_identity("user-bob")
        .with_name("Bob")
        .with_ttl(timedelta(minutes=15))
        .with_grants(api.VideoGrants(room_join=True, room="room-bob"))
    ).to_jwt()

    # 1. Token A claims room-alice
    claims_a = jwt.decode(token_a, api_secret, algorithms=["HS256"])
    assert claims_a["video"]["room"] == "room-alice"
    assert claims_a["sub"] == "user-alice"

    # 2. Token B claims room-bob
    claims_b = jwt.decode(token_b, api_secret, algorithms=["HS256"])
    assert claims_b["video"]["room"] == "room-bob"
    assert claims_b["sub"] == "user-bob"

    # 3. An attacker attempting to tamper token A to join room-bob fails signature verification
    parts = token_a.split(".")
    import base64
    payload_str = base64.urlsafe_b64decode(parts[1] + "==").decode("utf-8")
    tampered_payload = json.loads(payload_str)
    tampered_payload["video"]["room"] = "room-bob"
    
    # Re-encode payload without secret
    new_payload_b64 = base64.urlsafe_b64encode(json.dumps(tampered_payload).encode("utf-8")).decode("utf-8").rstrip("=")
    forged_token = f"{parts[0]}.{new_payload_b64}.{parts[2]}"

    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(forged_token, api_secret, algorithms=["HS256"])





def test_speech_adapter_contracts_and_interfaces():
    """Verify that all speech adapters satisfy the BaseSTT and BaseTTS contracts."""
    stt = DeepgramSTT()
    assert isinstance(stt, BaseSTT)
    assert hasattr(stt, "initialize")
    assert hasattr(stt, "push_audio")
    assert hasattr(stt, "stream_results")
    assert hasattr(stt, "close")
    assert hasattr(stt, "to_livekit_stt")

    tts_cartesia = CartesiaTTS()
    assert isinstance(tts_cartesia, BaseTTS)
    assert hasattr(tts_cartesia, "initialize")
    assert hasattr(tts_cartesia, "synthesize_stream")
    assert hasattr(tts_cartesia, "interrupt")
    assert hasattr(tts_cartesia, "close")
    assert hasattr(tts_cartesia, "to_livekit_tts")

    tts_eleven = ElevenLabsTTS()
    assert isinstance(tts_eleven, BaseTTS)
    assert hasattr(tts_eleven, "initialize")
    assert hasattr(tts_eleven, "synthesize_stream")
    assert hasattr(tts_eleven, "interrupt")
    assert hasattr(tts_eleven, "close")
    assert hasattr(tts_eleven, "to_livekit_tts")


@pytest.mark.asyncio
async def test_vad_stream_event_types_matching():
    """Verify that VAD stream event types match livekit.agents.vad.VADEventType."""
    vad = silero.VAD.load(sample_rate=16000)
    stream = vad.stream()

    # Silero VAD neural network window is 512 samples at 16kHz (1024 bytes)
    frame = AudioConverter.bytes_to_audio_frame(b"\x00\x00" * 512, sample_rate=16000, num_channels=1)
    for _ in range(3):
        stream.push_frame(frame)

    event_seen = False
    try:
        async with asyncio.timeout(2.0):
            async for event in stream:
                assert isinstance(event.type, VADEventType)
                assert event.type in (VADEventType.INFERENCE_DONE, VADEventType.START_OF_SPEECH, VADEventType.END_OF_SPEECH)
                event_seen = True
                break
    finally:
        await stream.aclose()

    assert event_seen is True
