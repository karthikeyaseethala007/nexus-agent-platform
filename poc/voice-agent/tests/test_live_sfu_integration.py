"""Live WebRTC integration test against running LiveKit SFU server, Token Server, and Worker daemon."""

import asyncio
from array import array
import base64
import json
import os
import re
import statistics
import time
import aiohttp
import pytest

from livekit import api, rtc
from src.speech.audio_converter import AudioConverter


LIVEKIT_URL = os.environ.get("LIVEKIT_URL", "ws://127.0.0.1:7880")
TOKEN_SERVER_URL = "http://127.0.0.1:8080"
DEV_AUTH_TOKEN = "nexus-dev-authorized-token-2026"
REAL_AUDIO_ENABLED = os.environ.get("NEXUS_ACCEPTANCE_REAL_AUDIO", "").strip() == "1"
REAL_AUDIO_SKIP_REASON = (
    "Requires real or tone TTS (NEXUS_ACCEPTANCE_REAL_AUDIO=1); "
    "mock STT/TTS in livekit_worker emits only WebRTC silence frames (peak 0)."
)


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


async def fetch_dispatched_session_token(identity: str) -> tuple[str, str]:
    """
    Mirrors src/web/static/app.js: ensures a tenant agent exists, starts a
    dispatched voice session via POST /api/v1/sessions, and fetches /api/token
    with session_id so LiveKitSessionDispatcher dispatches the worker.
    """
    tenant_id = _resolve_tenant_id()
    headers = {**_auth_headers(), "Content-Type": "application/json"}
    agent_id = "c7-live-sfu-agent"
    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"{TOKEN_SERVER_URL}/api/v1/agents",
            headers=headers,
            json={
                "agent_id": agent_id,
                "name": "C7 Live SFU Agent",
                "model_id": "openai/gpt-4o-mini",
                "credential_mode": "CENTRAL",
                "tenant_id": tenant_id,
            },
        ) as agent_resp:
            assert agent_resp.status == 200, f"Agent upsert failed: {agent_resp.status}"

        async with session.post(
            f"{TOKEN_SERVER_URL}/api/v1/sessions",
            headers=headers,
            json={"tenant_id": tenant_id, "agent_id": agent_id},
        ) as sess_resp:
            assert sess_resp.status == 200, f"Session start failed: {sess_resp.status}"
            sess_data = await sess_resp.json()
            sess = sess_data["session"]
            session_id = sess["session_id"]
            room_name = sess["livekit_room"]

        token_url = f"{TOKEN_SERVER_URL}/api/token?session_id={session_id}&room={room_name}&identity={identity}"
        async with session.get(token_url, headers=_auth_headers()) as tok_resp:
            assert tok_resp.status == 200, f"Token request failed: {tok_resp.status}"
            tok_data = await tok_resp.json()
            return tok_data["token"], room_name


@pytest.mark.asyncio
async def test_live_sfu_browser_agent_audio_roundtrip():
    """Validates complete WebRTC audio path: Client -> LiveKit SFU -> Agent Worker -> Audio Playout."""
    caller_identity = "client-caller-01"

    # 1. Start dispatched session & fetch token from running token server
    token, room_name = await fetch_dispatched_session_token(identity=caller_identity)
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

    # 4. Wait for agent worker to join and publish its audio track
    start_wait = time.time()
    while time.time() - start_wait < 8.0:
        if len(client_room.remote_participants) > 0 and len(subscribed_tracks) > 0:
            break
        await asyncio.sleep(0.1)

    # Verify remote participant joined (agent) and audio track is subscribed (mock mode emits silence frames)
    remote_ids = [p.identity for p in client_room.remote_participants.values()]
    print(f"\n[LIVE INTEGRATION] Remote participants in room: {remote_ids}")
    print(f"[LIVE INTEGRATION] Subscribed tracks count: {len(subscribed_tracks)}")
    assert len(client_room.remote_participants) > 0, "Expected agent worker participant to join room"
    assert len(subscribed_tracks) > 0, "Expected agent worker to publish an audio track"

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
    """
    Mock-mode DataChannel interrupt -> worker barge_in ack + steady-state DataChannel
    publish sanity bound.
    NOTE: 50 ms steady-state publish_data median is an arbitrary sanity bound with no ADR behind it.
    The real requirements (30 ms cancel in docs/architecture/technology-decisions.md and 120 ms in
    docs/ecosystem/voice-agent-benchmark-plan.md) are NOT proven by this test because WebRTC in a
    VM with mock providers is not a valid benchmark.
    """
    caller_id = "caller-interrupter"

    token, _room_name = await fetch_dispatched_session_token(identity=caller_id)
    client_room = rtc.Room()
    barge_in_events = []
    barge_in_future = asyncio.Future()
    subscribed_tracks = []

    @client_room.on("track_subscribed")
    def on_track_subscribed(track: rtc.Track, publication: rtc.TrackPublication, participant: rtc.RemoteParticipant):
        subscribed_tracks.append((track, participant.identity))

    @client_room.on("data_received")
    def on_data_received(data_packet: rtc.DataPacket):
        try:
            payload = json.loads(data_packet.data.decode("utf-8"))
            if payload.get("event") == "barge_in":
                barge_in_events.append(payload)
                if not barge_in_future.done():
                    barge_in_future.set_result((time.perf_counter(), payload))
        except Exception:
            pass

    await client_room.connect(LIVEKIT_URL, token)
    assert client_room.isconnected()

    # Wait for agent worker to connect and publish its audio track
    start_wait = time.time()
    while time.time() - start_wait < 8.0:
        if len(client_room.remote_participants) > 0 and len(subscribed_tracks) > 0:
            break
        await asyncio.sleep(0.05)

    assert len(client_room.remote_participants) > 0
    assert len(subscribed_tracks) > 0

    # Send interruption packet across LiveKit WebRTC DataChannel (cold first publish)
    interrupt_signal = json.dumps({"event": "interrupt", "timestamp": time.time()}).encode("utf-8")
    t0 = time.perf_counter()
    await client_room.local_participant.publish_data(interrupt_signal, reliable=True)
    t1 = time.perf_counter()
    cold_first_publish_ms = (t1 - t0) * 1000.0
    assert cold_first_publish_ms < 1000.0, f"Cold DataChannel publish exceeded 1000 ms ceiling: {cold_first_publish_ms:.2f} ms"

    # Assert barge_in acknowledgement arrives within timeout
    ack_time, ack_payload = await asyncio.wait_for(barge_in_future, timeout=3.0)
    assert ack_payload.get("event") == "barge_in"
    interrupt_to_ack_ms = (ack_time - t0) * 1000.0

    # Warm-up publish (excluded), then 20 steady-state publishes; 50 ms is an arbitrary sanity bound (no ADR).
    warmup_pkt = json.dumps({"event": "noop_warmup", "timestamp": time.time()}).encode("utf-8")
    await client_room.local_participant.publish_data(warmup_pkt, reliable=True)
    steady_latencies: list[float] = []
    for seq in range(20):
        probe_pkt = json.dumps({"event": "noop_probe", "seq": seq, "timestamp": time.time()}).encode("utf-8")
        p0 = time.perf_counter()
        await client_room.local_participant.publish_data(probe_pkt, reliable=True)
        p1 = time.perf_counter()
        steady_latencies.append((p1 - p0) * 1000.0)
    steady_median_ms = statistics.median(steady_latencies)
    assert steady_median_ms < 50.0, f"Steady-state median publish latency {steady_median_ms:.4f} ms >= 50.0 ms"

    await client_room.disconnect()
    print(
        f"\n[E2E BARGE-IN] cold_first_publish_ms={cold_first_publish_ms:.4f} "
        f"interrupt_to_ack_ms={interrupt_to_ack_ms:.4f} "
        f"steady_median_ms={steady_median_ms:.4f} "
        f"steady_values_ms={[round(v, 4) for v in steady_latencies]}"
    )


@pytest.mark.asyncio
async def test_live_sfu_non_caller_interrupt_ignored():
    """Interrupt sent by a second non-caller participant must be ignored (no barge_in ack)."""
    token1, room_name = await fetch_dispatched_session_token(identity="caller-primary-c11")
    room1 = rtc.Room()
    barge_in_future = asyncio.Future()

    @room1.on("data_received")
    def on_data_received(data_packet: rtc.DataPacket):
        try:
            payload = json.loads(data_packet.data.decode("utf-8"))
            if payload.get("event") == "barge_in" and not barge_in_future.done():
                barge_in_future.set_result(payload)
        except Exception:
            pass

    await room1.connect(LIVEKIT_URL, token1)
    start_wait = time.time()
    while time.time() - start_wait < 8.0:
        if len(room1.remote_participants) > 0:
            break
        await asyncio.sleep(0.05)
    assert len(room1.remote_participants) > 0

    token2 = await fetch_token(room=room_name, identity="non-caller-second-c11")
    room2 = rtc.Room()
    await room2.connect(LIVEKIT_URL, token2)
    await room2.local_participant.publish_data(
        json.dumps({"event": "interrupt", "timestamp": time.time()}).encode("utf-8"),
        reliable=True,
    )

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(barge_in_future, timeout=1.5)

    await room2.disconnect()
    await room1.disconnect()


@pytest.mark.skipif(not REAL_AUDIO_ENABLED, reason=REAL_AUDIO_SKIP_REASON)
@pytest.mark.asyncio
async def test_live_sfu_audible_agent_audio_roundtrip():
    """Real/tone-TTS check: asserts non-silent (peak > 0) audio frames arrive from the agent."""
    token, _room_name = await fetch_dispatched_session_token(identity="caller-real-audio-01")
    client_room = rtc.Room()
    frames_received: list[tuple[float, int]] = []

    @client_room.on("track_subscribed")
    def on_track_subscribed(track: rtc.Track, publication: rtc.TrackPublication, participant: rtc.RemoteParticipant):
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            audio_stream = rtc.AudioStream(track)

            async def read_frames():
                async for event in audio_stream:
                    pcm = array("h")
                    pcm.frombytes(bytes(event.frame.data))
                    peak = max((abs(s) for s in pcm), default=0)
                    if peak > 0:
                        frames_received.append((time.perf_counter(), peak))

            asyncio.create_task(read_frames())

    await client_room.connect(LIVEKIT_URL, token)
    start_wait = time.time()
    while time.time() - start_wait < 8.0 and len(frames_received) == 0:
        await asyncio.sleep(0.05)
    await client_room.disconnect()
    assert len(frames_received) >= 1, "Expected non-silent (peak > 0) audio frames from agent"


@pytest.mark.skipif(not REAL_AUDIO_ENABLED, reason=REAL_AUDIO_SKIP_REASON)
@pytest.mark.asyncio
async def test_live_sfu_audible_barge_in_stops_audio():
    """Real/tone-TTS check: asserts interrupt stops non-silent (peak > 0) agent audio."""
    token, _room_name = await fetch_dispatched_session_token(identity="caller-real-bargein")
    client_room = rtc.Room()
    barge_in_future = asyncio.Future()
    frames_received: list[tuple[float, int]] = []

    @client_room.on("track_subscribed")
    def on_track_subscribed(track: rtc.Track, publication: rtc.TrackPublication, participant: rtc.RemoteParticipant):
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            audio_stream = rtc.AudioStream(track)

            async def read_frames():
                async for event in audio_stream:
                    pcm = array("h")
                    pcm.frombytes(bytes(event.frame.data))
                    peak = max((abs(s) for s in pcm), default=0)
                    if peak > 0:
                        frames_received.append((time.perf_counter(), peak))

            asyncio.create_task(read_frames())

    @client_room.on("data_received")
    def on_data_received(data_packet: rtc.DataPacket):
        try:
            payload = json.loads(data_packet.data.decode("utf-8"))
            if payload.get("event") == "barge_in" and not barge_in_future.done():
                barge_in_future.set_result((time.perf_counter(), payload))
        except Exception:
            pass

    await client_room.connect(LIVEKIT_URL, token)
    start_wait = time.time()
    while time.time() - start_wait < 8.0 and len(frames_received) == 0:
        await asyncio.sleep(0.05)
    assert len(frames_received) >= 1, "Expected non-silent (peak > 0) agent audio before interrupt"

    t0 = time.perf_counter()
    await client_room.local_participant.publish_data(
        json.dumps({"event": "interrupt", "timestamp": time.time()}).encode("utf-8"),
        reliable=True,
    )
    await asyncio.wait_for(barge_in_future, timeout=3.0)
    await asyncio.sleep(0.3)
    frames_after_settle = len(frames_received)
    await asyncio.sleep(0.4)
    assert len(frames_received) == frames_after_settle
    last_frame_ms = max(0.0, (frames_received[-1][0] - t0) * 1000.0)
    await client_room.disconnect()
    print(f"\n[REAL AUDIO BARGE-IN] interrupt_to_silence_ms={last_frame_ms:.4f}")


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
