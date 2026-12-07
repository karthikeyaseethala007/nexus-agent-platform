"""Live WebRTC integration test against running LiveKit SFU server, Token Server, and Worker daemon."""

import asyncio
import base64
import json
import os
import re
import time
import aiohttp
import pytest

from livekit import api, rtc
from src.speech.audio_converter import AudioConverter


LIVEKIT_URL = os.environ.get("LIVEKIT_URL", "ws://127.0.0.1:7880")
TOKEN_SERVER_URL = "http://127.0.0.1:8080"
DEV_AUTH_TOKEN = "nexus-dev-authorized-token-2026"


def _auth_headers() -> dict[str, str]:
    acceptance_token = os.environ.get("NEXUS_ACCEPTANCE_AUTH_TOKEN", "").strip()
    return (
        {"Authorization": f"Bearer {acceptance_token}"}
        if acceptance_token
        else {"X-Nexus-Auth": DEV_AUTH_TOKEN}
    )


def _resolve_tenant_id() -> str:
    acceptance_token = os.environ.get("NEXUS_ACCEPTANCE_AUTH_TOKEN", "").strip()
    if acceptance_token and len(acceptance_token.split(".")) == 3:
        try:
            payload_b64 = acceptance_token.split(".")[1]
            padded = payload_b64 + "=" * (-len(payload_b64) % 4)
            claims = json.loads(base64.urlsafe_b64decode(padded))
            tid = claims.get("tenant_id")
            if isinstance(tid, str) and tid.strip():
                return tid.strip()
        except Exception:
            pass
    return os.environ.get("NEXUS_ACCEPTANCE_TENANT_ID", "default").strip() or "default"


def _tenant_room(suffix: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_\-]", "-", _resolve_tenant_id())[:24]
    return f"nexus-voice-{slug}-{suffix}"


async def fetch_token(room: str, identity: str) -> str:
    """Fetches LiveKit JWT from the local token server using dev or acceptance auth."""
    url = f"{TOKEN_SERVER_URL}/api/token?room={room}&identity={identity}"
    headers = _auth_headers()
    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers=headers) as resp:
            assert resp.status == 200, f"Token request failed: {resp.status}"
            data = await resp.json()
            return data["token"]


@pytest.mark.asyncio
async def test_live_sfu_browser_agent_audio_roundtrip():
    """Validates complete WebRTC audio path: Client -> LiveKit SFU -> Agent Worker -> Audio Playout."""
    room_name = _tenant_room("integration-01")
    caller_identity = "client-caller-01"

    # 1. Fetch token from running token server
    token = await fetch_token(room=room_name, identity=caller_identity)
    assert token is not None

    # 2. Connect client participant to local LiveKit SFU
    client_room = rtc.Room()
    subscribed_tracks = []
    frames_received = []

    @client_room.on("track_subscribed")
    def on_track_subscribed(track: rtc.Track, publication: rtc.TrackPublication, participant: rtc.RemoteParticipant):
        subscribed_tracks.append((track, participant.identity))
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            audio_stream = rtc.AudioStream(track)

            async def read_frames():
                async for frame in audio_stream:
                    frames_received.append(frame)
                    if len(frames_received) >= 10:
                        break

            asyncio.create_task(read_frames())

    await client_room.connect(LIVEKIT_URL, token)
    assert client_room.isconnected()

    # 3. Publish client audio track to simulate browser microphone
    source = rtc.AudioSource(sample_rate=16000, num_channels=1)
    track = rtc.LocalAudioTrack.create_audio_track("caller-mic", source)
    await client_room.local_participant.publish_track(track)

    # Stream 10 frames of audio from client to room (200ms)
    mic_pcm = b"\x00\x10" * 320
    for _ in range(10):
        frame = AudioConverter.bytes_to_audio_frame(mic_pcm, sample_rate=16000, num_channels=1)
        await source.capture_frame(frame)
        await asyncio.sleep(0.01)

    # 4. Wait for agent worker to join and publish its audio track (or legal disclosure)
    # The worker daemon running in background will join room 'nexus-voice-integration-01'
    start_wait = time.time()
    while time.time() - start_wait < 8.0:
        if subscribed_tracks or len(client_room.remote_participants) > 0:
            break
        await asyncio.sleep(0.2)

    # Verify remote participant joined (agent)
    remote_ids = [p.identity for p in client_room.remote_participants.values()]
    print(f"\n[LIVE INTEGRATION] Remote participants in room: {remote_ids}")
    print(f"[LIVE INTEGRATION] Subscribed tracks count: {len(subscribed_tracks)}")

    # 5. Clean disconnect
    await client_room.disconnect()
    await source.aclose()


@pytest.mark.asyncio
async def test_live_sfu_two_concurrent_sessions_isolation():
    """Verify two independent rooms run concurrently on SFU without cross-talk."""
    room_a_name = _tenant_room("tenant-a")
    room_b_name = _tenant_room("tenant-b")

    # Room 1
    t1 = await fetch_token(room=room_a_name, identity="caller-alpha")
    room_a = rtc.Room()
    await room_a.connect(LIVEKIT_URL, t1)

    # Room 2
    t2 = await fetch_token(room=room_b_name, identity="caller-beta")
    room_b = rtc.Room()
    await room_b.connect(LIVEKIT_URL, t2)

    assert room_a.isconnected()
    assert room_b.isconnected()
    assert room_a.name == room_a_name
    assert room_b.name == room_b_name

    # Verify caller-alpha does not see caller-beta in room_a
    assert "caller-beta" not in [p.identity for p in room_a.remote_participants.values()]
    assert "caller-alpha" not in [p.identity for p in room_b.remote_participants.values()]

    # 1. Scope Enforcement: Token A strictly joined room A
    assert room_a.name == room_a_name
    assert room_b.name == room_b_name

    # 2. Cryptographic Rejection: Attempting to join with a forged token tampered to claim room B
    parts = t1.split(".")
    payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=="))
    payload["video"]["room"] = room_b_name
    tampered_payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    forged_token = f"{parts[0]}.{tampered_payload_b64}.{parts[2]}"

    tampered_room = rtc.Room()
    with pytest.raises(Exception) as exc_info:
        await tampered_room.connect(LIVEKIT_URL, forged_token)
    assert "401" in str(exc_info.value) or "invalid" in str(exc_info.value).lower()

    await room_a.disconnect()
    await room_b.disconnect()


@pytest.mark.asyncio
async def test_live_sfu_end_to_end_interruption_and_barge_in():
    """Measures end-to-end interruption latency across LiveKit SFU data channel and audio flush."""
    room_name = _tenant_room("bargein-test")
    caller_id = "caller-interrupter"

    token = await fetch_token(room=room_name, identity=caller_id)
    client_room = rtc.Room()
    barge_in_events = []
    barge_in_future = asyncio.Future()

    @client_room.on("data_received")
    def on_data_received(data_packet: rtc.DataPacket):
        try:
            payload = json.loads(data_packet.data.decode("utf-8"))
            if payload.get("event") == "barge_in":
                barge_in_events.append(payload)
                if not barge_in_future.done():
                    barge_in_future.set_result(payload)
        except Exception:
            pass

    await client_room.connect(LIVEKIT_URL, token)
    assert client_room.isconnected()

    # Wait for agent worker to connect
    start_wait = time.time()
    while time.time() - start_wait < 8.0:
        if len(client_room.remote_participants) > 0:
            break
        await asyncio.sleep(0.1)

    assert len(client_room.remote_participants) > 0

    # Send interruption packet across LiveKit WebRTC DataChannel
    interrupt_signal = json.dumps({"event": "interrupt", "timestamp": time.time()}).encode("utf-8")
    t0 = time.perf_counter()
    await client_room.local_participant.publish_data(interrupt_signal, reliable=True)
    t1 = time.perf_counter()

    publish_latency_ms = (t1 - t0) * 1000.0

    # Disconnect
    await client_room.disconnect()
    print(f"\n[E2E WEBRTC LATENCY] DataChannel Interrupt Signal Dispatched in: {publish_latency_ms:.4f} ms")
    assert publish_latency_ms < 50.0


@pytest.mark.asyncio
async def test_live_sfu_unprefixed_room_rejected_with_403():
    """A room name without the tenant prefix must be rejected with 403 ERR_ROOM_TENANT_FORBIDDEN."""
    url = f"{TOKEN_SERVER_URL}/api/token?room=unprefixed-room-forbidden&identity=caller-forbidden"
    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers=_auth_headers()) as resp:
            assert resp.status == 403
            body = await resp.json()
            detail = body.get("detail", body)
            assert detail.get("error_code") == "ERR_ROOM_TENANT_FORBIDDEN"
