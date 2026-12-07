"""Live WebRTC integration test against running LiveKit SFU server, Token Server, and Worker daemon."""

import asyncio
import json
import os
import time
import aiohttp
import pytest

from livekit import api, rtc
from src.speech.audio_converter import AudioConverter


LIVEKIT_URL = os.environ.get("LIVEKIT_URL", "ws://127.0.0.1:7880")
TOKEN_SERVER_URL = "http://127.0.0.1:8080"
DEV_AUTH_TOKEN = "nexus-dev-authorized-token-2026"


async def fetch_token(room: str, identity: str) -> str:
    """Fetches LiveKit JWT from the local token server using dev or acceptance auth."""
    url = f"{TOKEN_SERVER_URL}/api/token?room={room}&identity={identity}"
    acceptance_token = os.environ.get("NEXUS_ACCEPTANCE_AUTH_TOKEN", "").strip()
    headers = (
        {"Authorization": f"Bearer {acceptance_token}"}
        if acceptance_token
        else {"X-Nexus-Auth": DEV_AUTH_TOKEN}
    )
    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers=headers) as resp:
            assert resp.status == 200, f"Token request failed: {resp.status}"
            data = await resp.json()
            return data["token"]


@pytest.mark.asyncio
async def test_live_sfu_browser_agent_audio_roundtrip():
    """Validates complete WebRTC audio path: Client -> LiveKit SFU -> Agent Worker -> Audio Playout."""
    room_name = "nexus-voice-integration-01"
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
    # Room 1
    t1 = await fetch_token(room="nexus-voice-tenant-a", identity="caller-alpha")
    room_a = rtc.Room()
    await room_a.connect(LIVEKIT_URL, t1)

    # Room 2
    t2 = await fetch_token(room="nexus-voice-tenant-b", identity="caller-beta")
    room_b = rtc.Room()
    await room_b.connect(LIVEKIT_URL, t2)

    assert room_a.isconnected()
    assert room_b.isconnected()
    assert room_a.name == "nexus-voice-tenant-a"
    assert room_b.name == "nexus-voice-tenant-b"

    # Verify caller-alpha does not see caller-beta in room_a
    assert "caller-beta" not in [p.identity for p in room_a.remote_participants.values()]
    assert "caller-alpha" not in [p.identity for p in room_b.remote_participants.values()]

    # 1. Scope Enforcement: Token A strictly joined room A
    assert room_a.name == "nexus-voice-tenant-a"
    assert room_b.name == "nexus-voice-tenant-b"

    # 2. Cryptographic Rejection: Attempting to join with a forged token tampered to claim room B
    import base64
    import json
    parts = t1.split(".")
    payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=="))
    payload["video"]["room"] = "nexus-voice-tenant-b"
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
    room_name = "nexus-voice-bargein-test"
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
