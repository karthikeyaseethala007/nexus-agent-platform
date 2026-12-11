"""D.6.3 focused regression tests: disclosure delivery, consent producer, edge lifecycle.

All transports are mocked/faked. These tests prove local dispatch, failure
propagation, and gate timing only — they do NOT prove remote playback or
caller audibility on a live SFU/PSTN path.
"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any, List, Optional

import pytest

from src.core.livekit_agent import LiveKitVoiceAgent
from src.core.session import VoiceSession
from src.speech.base import BaseTTS, TTSAudioChunk
from src.speech.mock_speech import MockSTT, MockTTS


class _FakeAudioSource:
    def __init__(self) -> None:
        self.frames: List[Any] = []
        self.cleared = 0

    async def capture_frame(self, frame: Any) -> None:
        self.frames.append(frame)

    def clear_queue(self) -> None:
        self.cleared += 1


def _make_agent(
    *,
    on_agent_audio_chunk: Any = None,
    sample_rate: int = 24000,
    with_source: bool = True,
) -> LiveKitVoiceAgent:
    agent = LiveKitVoiceAgent(
        room_name="nexus-d63-room",
        participant_identity="nexus-agent-d63",
        tenant_id="tenant-a",
        agent_id="agent-a",
        stt=MockSTT(),
        tts=MockTTS(sample_rate=24000),
        disclosure_message="Legal disclosure message.",
        sample_rate=sample_rate,
        on_agent_audio_chunk=on_agent_audio_chunk,
    )
    agent.is_connected = True
    if with_source:
        agent.audio_source = _FakeAudioSource()
    return agent


def _make_session(
    *,
    session_id: str = "sess-d63",
    tts: Any = None,
    sink: Any = None,
    flush: Any = None,
) -> VoiceSession:
    return VoiceSession(
        session_id=session_id,
        tenant_id="tenant-a",
        agent_id="agent-a",
        stt=MockSTT(),
        tts=tts or MockTTS(),
        disclosure_message="Legal disclosure message.",
        on_tts_audio_chunk=sink,
        on_tts_transport_flush=flush,
    )


# ---------------------------------------------------------------------------
# C-001/C-002: exactly-one-transport delivery and fail-closed semantics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deliver_uses_carrier_callback_only_no_duplication_and_resamples() -> None:
    delivered: List[Any] = []
    agent = _make_agent(
        on_agent_audio_chunk=lambda b, r: delivered.append((b, r)),
        sample_rate=16000,
        with_source=True,
    )
    source = agent.audio_source
    assert source is not None
    chunk = TTSAudioChunk(audio_bytes=b"\x01\x00" * 240, sample_rate=24000, is_final=False)
    await agent._deliver_tts_chunk(chunk)
    assert source.frames == [], "carrier-configured agent must not also publish to LiveKit AudioSource"
    assert len(delivered) == 1
    payload, rate = delivered[0]
    assert rate == 16000, "carrier callback must receive audio resampled to the agent/transport rate"
    assert payload != chunk.audio_bytes
    assert len(payload) > 0


@pytest.mark.asyncio
async def test_deliver_livekit_only_when_no_carrier_callback() -> None:
    agent = _make_agent(on_agent_audio_chunk=None, with_source=True)
    source = agent.audio_source
    assert source is not None
    await agent._deliver_tts_chunk(TTSAudioChunk(audio_bytes=b"\x02\x00" * 240, sample_rate=24000, is_final=False))
    assert len(source.frames) == 1


@pytest.mark.asyncio
async def test_deliver_fails_closed_without_transport() -> None:
    agent = _make_agent(on_agent_audio_chunk=None, with_source=False)
    with pytest.raises(RuntimeError, match="TTS_TRANSPORT_NOT_CONFIGURED"):
        await agent._deliver_tts_chunk(TTSAudioChunk(audio_bytes=b"\x03\x00" * 10, sample_rate=24000, is_final=False))
    assert await agent._flush_tts_transport() is False


@pytest.mark.asyncio
async def test_deliver_carrier_rejection_and_closed_gate_raise() -> None:
    agent = _make_agent(on_agent_audio_chunk=lambda b, r: False, with_source=False)
    with pytest.raises(RuntimeError, match="CARRIER_TRANSPORT_REJECTED_AUDIO"):
        await agent._deliver_tts_chunk(TTSAudioChunk(audio_bytes=b"\x04\x00" * 10, sample_rate=24000, is_final=False))

    agent2 = _make_agent(on_agent_audio_chunk=lambda b, r: [], with_source=False)
    agent2.is_connected = False
    with pytest.raises(RuntimeError, match="TRANSPORT_NOT_OPEN_FOR_AUDIO"):
        await agent2._deliver_tts_chunk(TTSAudioChunk(audio_bytes=b"\x04\x00" * 10, sample_rate=24000, is_final=False))


@pytest.mark.asyncio
async def test_deliver_empty_final_chunk_is_noop_not_rejection() -> None:
    # Provider final/done markers are empty chunks; _stream_speech_loop passes
    # them to _deliver_tts_chunk. They must not be treated as transport
    # rejections (carrier callback returning False for empty audio) nor as
    # no-transport failures.
    calls: List[Any] = []
    agent = _make_agent(on_agent_audio_chunk=lambda b, r: calls.append(b) or False, with_source=False)
    await agent._deliver_tts_chunk(TTSAudioChunk(audio_bytes=b"", sample_rate=24000, is_final=True))
    assert calls == []
    agent2 = _make_agent(on_agent_audio_chunk=None, with_source=False)
    await agent2._deliver_tts_chunk(TTSAudioChunk(audio_bytes=b"", sample_rate=24000, is_final=True))


@pytest.mark.asyncio
async def test_disclosure_gate_opens_only_after_sink_delivery_and_flush() -> None:
    order: List[str] = []
    received: List[bytes] = []

    def sink(chunk: TTSAudioChunk) -> None:
        order.append("sink")
        received.append(chunk.audio_bytes)

    def flush() -> bool:
        order.append("flush")
        return True

    sess = _make_session(sink=sink, flush=flush)
    await sess.start(defer_disclosure=True)
    await sess.play_disclosure()
    assert sess.disclosure_satisfied is True
    assert b"".join(received), "disclosure sink must receive actual TTS payload bytes"
    assert order[-1] == "flush", "flush/drain must run after the final sink delivery"
    assert order.count("flush") == 1
    await sess.terminate(reason="CLEANUP")


@pytest.mark.asyncio
async def test_disclosure_fails_closed_when_sink_returns_false() -> None:
    sess = _make_session(sink=lambda chunk: False)
    await sess.start(defer_disclosure=True)
    with pytest.raises(RuntimeError, match="DISCLOSURE_INTERRUPTED_OR_FAILED"):
        await sess.play_disclosure()
    assert sess.disclosure_satisfied is False
    await sess.terminate(reason="CLEANUP")


@pytest.mark.asyncio
async def test_disclosure_fails_closed_when_flush_returns_false() -> None:
    received: List[bytes] = []
    sess = _make_session(
        sink=lambda chunk: received.append(chunk.audio_bytes),
        flush=lambda: False,
    )
    await sess.start(defer_disclosure=True)
    with pytest.raises(RuntimeError, match="DISCLOSURE_INTERRUPTED_OR_FAILED"):
        await sess.play_disclosure()
    assert sess.disclosure_satisfied is False
    assert b"".join(received), "bytes reached sink but flush failure must still keep gate closed"
    await sess.terminate(reason="CLEANUP")


class _SlowTTS(BaseTTS):
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def initialize(self) -> None:
        return None

    async def synthesize_stream(self, text: str):
        yield TTSAudioChunk(audio_bytes=b"\x05\x00" * 120, sample_rate=24000, is_final=False)
        self.started.set()
        await self.release.wait()
        yield TTSAudioChunk(audio_bytes=b"\x05\x00" * 120, sample_rate=24000, is_final=True)

    async def interrupt(self) -> None:
        self.release.set()

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_disclosure_cancellation_leaves_gate_closed() -> None:
    tts = _SlowTTS()
    received: List[bytes] = []
    sess = _make_session(tts=tts, sink=lambda chunk: received.append(chunk.audio_bytes))
    await sess.start(defer_disclosure=True)
    task = asyncio.create_task(sess.play_disclosure())
    await tts.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sess.disclosure_satisfied is False
    await sess.terminate(reason="CLEANUP")


@pytest.mark.asyncio
async def test_disclosure_cross_session_isolation() -> None:
    received_a: List[bytes] = []
    received_b: List[bytes] = []
    sess_a = _make_session(session_id="sess-a", sink=lambda c: received_a.append(c.audio_bytes))
    sess_b = _make_session(session_id="sess-b", sink=lambda c: received_b.append(c.audio_bytes))
    await sess_a.start(defer_disclosure=True)
    await sess_b.start(defer_disclosure=True)
    await sess_a.play_disclosure()
    assert sess_a.disclosure_satisfied is True
    assert b"".join(received_a)
    assert received_b == [], "session A disclosure audio must never reach session B transport"
    assert sess_b.disclosure_satisfied is False
    await sess_a.terminate(reason="CLEANUP")
    await sess_b.terminate(reason="CLEANUP")


@pytest.mark.asyncio
async def test_empty_disclosure_cannot_satisfy_gate() -> None:
    class _EmptyFinalTTS(BaseTTS):
        async def initialize(self) -> None:
            return None

        async def synthesize_stream(self, text: str):
            yield TTSAudioChunk(audio_bytes=b"", sample_rate=24000, is_final=True)

        async def interrupt(self) -> None:
            return None

        async def close(self) -> None:
            return None

    received: List[bytes] = []
    sess = _make_session(tts=_EmptyFinalTTS(), sink=lambda c: received.append(c.audio_bytes))
    await sess.start(defer_disclosure=True)
    with pytest.raises(RuntimeError, match="DISCLOSURE_INTERRUPTED_OR_FAILED"):
        await sess.play_disclosure()
    assert sess.disclosure_satisfied is False
    assert received == []
    await sess.terminate(reason="CLEANUP")


# ---------------------------------------------------------------------------
# Review M-2 (carrier parity, F-02 preserved): STT consent gate in phone mode
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_carrier_mode_stt_requires_consent_room_path() -> None:
    from src.telephony.media_runtime import CarrierMediaSessionRunner

    async def _noop_sender(_payload: str) -> None:
        return None

    # Carrier/phone mode without recording consent: room-path audio must not
    # reach STT (mirrors carrier pump _inbound_capture_permitted).
    stt_no = MockSTT()
    runner_no = CarrierMediaSessionRunner(
        carrier="twilio", tenant_id="tenant-a", agent_id="agent-a",
        call_sid="CA_M2_NO", websocket_sender=_noop_sender,
        stt=stt_no, tts=MockTTS(), recording_consent_granted=False,
    )
    await runner_no.start()
    assert runner_no.agent.session.disclosure_satisfied is True
    await runner_no.agent.session.handle_user_audio_chunk(b"\x01\x00" * 160)
    assert stt_no._received_audio_bytes == 0
    assert len(runner_no.agent.session._capture_buffer) == 0
    await runner_no.close()

    # Carrier/phone mode with consent granted: STT receives audio + capture.
    stt_yes = MockSTT()
    runner_yes = CarrierMediaSessionRunner(
        carrier="twilio", tenant_id="tenant-a", agent_id="agent-a",
        call_sid="CA_M2_YES", websocket_sender=_noop_sender,
        stt=stt_yes, tts=MockTTS(), recording_consent_granted=True,
    )
    await runner_yes.start()
    await runner_yes.agent.session.handle_user_audio_chunk(b"\x01\x00" * 160)
    assert stt_yes._received_audio_bytes > 0
    assert len(runner_yes.agent.session._capture_buffer) == 1
    await runner_yes.close()


@pytest.mark.asyncio
async def test_webrtc_stt_behavior_unchanged_without_carrier_flag() -> None:
    # F-02 preserved: a plain (WebRTC) session does NOT require recording
    # consent for transient STT after disclosure.
    stt = MockSTT()
    sess = _make_session(tts=MockTTS())
    sess.stt = stt
    await sess.start(defer_disclosure=True)
    await sess.play_disclosure()
    assert sess._stt_requires_recording_consent is False
    await sess.handle_user_audio_chunk(b"\x01\x00" * 160)
    assert stt._received_audio_bytes > 0
    assert sess.recording_consent_state == "NONE"
    await sess.terminate(reason="CLEANUP")


# ---------------------------------------------------------------------------
# C-003: ElevenLabs final-frame signaling independent of payload
# ---------------------------------------------------------------------------


class _FakeElevenWS:
    def __init__(self, msgs: List[str]) -> None:
        self._msgs = list(msgs)
        self.sent: List[str] = []

    async def send(self, data: str) -> None:
        self.sent.append(data)

    async def recv(self) -> str:
        if not self._msgs:
            raise RuntimeError("fake elevenlabs ws exhausted")
        return self._msgs.pop(0)

    async def close(self) -> None:
        return None


def _eleven_tts(msgs: List[str]):
    from src.speech.elevenlabs_tts import ElevenLabsTTS

    tts = ElevenLabsTTS(api_key="test-key-not-real")
    tts.is_connected = True
    tts._ws = _FakeElevenWS(msgs)  # type: ignore[assignment]
    return tts


@pytest.mark.asyncio
async def test_elevenlabs_nonempty_final_frame() -> None:
    pcm1 = b"\x01\x00" * 100
    pcm2 = b"\x02\x00" * 100
    tts = _eleven_tts([
        json.dumps({"audio": base64.b64encode(pcm1).decode(), "isFinal": False}),
        json.dumps({"audio": base64.b64encode(pcm2).decode(), "isFinal": True}),
    ])
    chunks = [c async for c in tts.synthesize_stream("hello")]
    assert b"".join(c.audio_bytes for c in chunks) == pcm1 + pcm2
    assert chunks[-1].is_final is True


@pytest.mark.asyncio
async def test_elevenlabs_empty_final_frame_still_signals_finality() -> None:
    pcm1 = b"\x01\x00" * 100
    tts = _eleven_tts([
        json.dumps({"audio": base64.b64encode(pcm1).decode(), "isFinal": False}),
        json.dumps({"audio": "", "isFinal": True}),
    ])
    chunks = [c async for c in tts.synthesize_stream("hello")]
    assert chunks[0].audio_bytes == pcm1
    assert chunks[-1].audio_bytes == b""
    assert chunks[-1].is_final is True


@pytest.mark.asyncio
async def test_elevenlabs_empty_only_stream_yields_single_empty_final() -> None:
    tts = _eleven_tts([json.dumps({"isFinal": True})])
    chunks = [c async for c in tts.synthesize_stream("hello")]
    assert len(chunks) == 1
    assert chunks[0].audio_bytes == b""
    assert chunks[0].is_final is True


@pytest.mark.asyncio
async def test_elevenlabs_provider_error_propagates() -> None:
    tts = _eleven_tts([])
    with pytest.raises(RuntimeError):
        [c async for c in tts.synthesize_stream("hello")]


# ---------------------------------------------------------------------------
# EDGE-CG-01: authenticated producer client + runner payload binding
# ---------------------------------------------------------------------------


class _FakeClientWS:
    def __init__(self) -> None:
        self.sent: List[str] = []
        self.closed = False
        self._q: asyncio.Queue[Any] = asyncio.Queue()

    async def send(self, data: str) -> None:
        self.sent.append(data)

    def feed(self, item: Any) -> None:
        self._q.put_nowait(item)

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        while True:
            item = await self._q.get()
            if item is None:
                return
            yield item

    async def close(self) -> None:
        self.closed = True
        self._q.put_nowait(None)


@pytest.mark.asyncio
async def test_edge_client_sends_control_and_forwards_inbound_audio() -> None:
    from src.telephony.edge_worker_client import EdgeInternalWorkerClient

    fake = _FakeClientWS()
    forwarded: List[Any] = []
    got_audio = asyncio.Event()

    def on_audio(pcm: bytes, rate: int) -> None:
        forwarded.append((pcm, rate))
        got_audio.set()

    client = EdgeInternalWorkerClient(
        "ws://edge.internal/edge/v1/internal/stream",
        "worker-1",
        ws=fake,
        on_audio_frame=on_audio,
    )
    await client.connect()
    payload = json.dumps({"msg_type": "consent_gate", "seq": 1})
    await client.send_control(payload)
    assert fake.sent == [payload]

    pcm = b"\x07\x00" * 160
    fake.feed(json.dumps({
        "msg_type": "audio", "sample_rate": 16000,
        "payload_b64": base64.b64encode(pcm).decode(),
    }))
    await asyncio.wait_for(got_audio.wait(), timeout=2.0)
    assert forwarded == [(pcm, 16000)]

    fake.feed("not-json{")
    await asyncio.sleep(0.05)
    assert client.malformed_frames == 1
    await client.close()
    assert fake.closed is True
    assert client.is_connected is False


@pytest.mark.asyncio
async def test_edge_client_fresh_header_token_per_connect() -> None:
    from src.telephony import edge_worker_client as client_mod
    from src.telephony.edge_worker_client import EdgeInternalWorkerClient

    captured: List[Any] = []
    fake_sockets: List[_FakeClientWS] = []

    async def fake_connect(url: str, additional_headers: Any = None):
        captured.append((url, dict(additional_headers or {})))
        ws = _FakeClientWS()
        fake_sockets.append(ws)
        return ws

    tokens = iter(["token-one", "token-two"])
    client = EdgeInternalWorkerClient(
        "wss://edge.example/edge/v1/internal/stream",
        "worker-9",
        token_provider=lambda: next(tokens),
    )
    orig = client_mod.websockets.connect
    client_mod.websockets.connect = fake_connect  # type: ignore[misc]
    try:
        await client.connect()
        await client.close()
        await client.connect()
        await client.close()
    finally:
        client_mod.websockets.connect = orig  # type: ignore[misc]
    assert [h["Authorization"] for _u, h in captured] == ["Bearer token-one", "Bearer token-two"]
    assert all(h["X-Nexus-Worker-Id"] == "worker-9" for _u, h in captured)


@pytest.mark.asyncio
async def test_edge_client_send_without_connection_raises() -> None:
    from src.telephony.edge_worker_client import EdgeInternalWorkerClient

    client = EdgeInternalWorkerClient("ws://edge.internal/x", "worker-1", token="tok")
    with pytest.raises(RuntimeError, match="EDGE_INTERNAL_NOT_CONNECTED"):
        await client.send_control("{}")


@pytest.mark.asyncio
async def test_runner_consent_gate_payload_binding_and_monotonic_seq() -> None:
    from src.telephony.carrier_edge import ActiveEdgeHandle, CarrierEgressGate
    from src.telephony.media_runtime import CarrierMediaSessionRunner

    sent: List[str] = []

    async def _noop_sender(_payload: str) -> None:
        return None

    runner = CarrierMediaSessionRunner(
        carrier="twilio",
        tenant_id="tenant-edge",
        agent_id="agent-edge",
        call_sid="CA_EDGE_1",
        websocket_sender=_noop_sender,
        stt=MockSTT(),
        tts=MockTTS(),
        recording_consent_granted=True,
        fencing_generation=7,
        edge_session_id="edge-sess-1",
        edge_control_sender=lambda p: sent.append(p),
    )
    runner.agent.session._disclosure_played = True
    await runner.sync_edge_consent_gate()
    await runner.sync_edge_consent_gate()
    assert len(sent) == 2
    first = json.loads(sent[0])
    second = json.loads(sent[1])
    for payload in (first, second):
        assert payload["msg_type"] == "consent_gate"
        assert payload["tenant_id"] == "tenant-edge"
        assert payload["carrier"] == "twilio"
        assert payload["call_sid"] == "CA_EDGE_1"
        assert payload["edge_session_id"] == "edge-sess-1"
        assert payload["generation"] == 7
        assert payload["disclosure_satisfied"] is True
        assert payload["recording_consent_granted"] is True
    assert (first["seq"], second["seq"]) == (1, 2), "seq must be monotonic within the producer"

    # The same payload shape applies cleanly at the receiver.
    gate = CarrierEgressGate(carrier="twilio", raw_sender=_noop_sender)
    handle = ActiveEdgeHandle(
        tenant_id="tenant-edge", carrier="twilio", call_sid="CA_EDGE_1",
        edge_session_id="edge-sess-1", fencing_generation=7, egress_gate=gate,
    )
    assert handle.apply_consent_gate_message(second) is True
    assert handle.is_inbound_capture_permitted() is True
    await runner.close()


@pytest.mark.asyncio
async def test_enqueue_agent_audio_rejects_when_not_accepting() -> None:
    from src.telephony.media_runtime import CarrierMediaSessionRunner

    async def _noop_sender(_payload: str) -> None:
        return None

    runner = CarrierMediaSessionRunner(
        carrier="twilio",
        tenant_id="tenant-edge",
        agent_id="agent-edge",
        call_sid="CA_EDGE_2",
        websocket_sender=_noop_sender,
        stt=MockSTT(),
        tts=MockTTS(),
        recording_consent_granted=True,
    )
    assert runner.enqueue_agent_audio(b"\x01\x00" * 160, source_sample_rate=24000) is True
    runner._begin_shutdown_sync(reason="TEST_CLOSE")
    assert runner.enqueue_agent_audio(b"\x01\x00" * 160, source_sample_rate=24000) is False
    await runner.close()
