"""Focused offline tests for Exotel/Twilio phone disclosure gating and VoiceSession.speak() authorization."""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any, List

import pytest

from src.core.config_schema import ConfigurationError
from src.core.events import VoiceEventType
from src.core.session import ConversationState, VoiceSession
from src.speech.mock_speech import MockSTT, MockTTS
from src.telephony.media_runtime import CarrierMediaSessionRunner


class _SlowDisclosureTTS(MockTTS):
    def __init__(self, *, fail: bool = False, delay: float = 0.05) -> None:
        super().__init__()
        self.fail = fail
        self.delay = delay
        self.spoken_texts: List[str] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.wait_for_release = False

    async def synthesize_stream(self, text: str):
        self.spoken_texts.append(text)
        self.started.set()
        if self.wait_for_release:
            await self.release.wait()
        elif self.delay > 0:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("tts_disclosure_boom")
        async for chunk in super().synthesize_stream(text):
            yield chunk


def _make_twilio_media_msg(pcm_bytes: bytes) -> str:
    payload = base64.b64encode(b"\xff" * max(1, len(pcm_bytes) // 2)).decode("ascii")
    return json.dumps({"event": "media", "streamSid": "MZ_1", "media": {"payload": payload}})


def _make_exotel_media_msg(pcm_bytes: bytes) -> str:
    payload = base64.b64encode(pcm_bytes).decode("ascii")
    return json.dumps({"event": "media", "stream_sid": "EX_1", "media": {"payload": payload}})


@pytest.mark.asyncio
@pytest.mark.parametrize("carrier", ["exotel", "twilio"])
async def test_phone_path_blocks_pre_disclosure_audio_and_discards_without_replay(carrier: str) -> None:
    sent: List[str] = []
    stt = MockSTT()
    tts = _SlowDisclosureTTS(delay=0.01)
    runner = CarrierMediaSessionRunner(
        carrier=carrier,
        tenant_id="tenant-phone",
        agent_id="agent-phone",
        call_sid=f"call-{carrier}-1",
        websocket_sender=lambda msg: sent.append(msg),
        stt=stt,
        tts=tts,
        recording_consent_granted=True,
    )
    assert runner.agent.session.disclosure_message
    assert runner.agent.session.disclosure_satisfied is False

    # Pre-disclosure inbound PCM16 and carrier WS frames must be discarded, not buffered
    pcm = b"\x01\x02" * 160
    runner._on_inbound_pcm16(pcm)
    ws_msg = _make_exotel_media_msg(pcm) if carrier == "exotel" else _make_twilio_media_msg(pcm)
    await runner.handle_ws_message(ws_msg)

    assert len(runner._inbound_queue) == 0
    assert len(runner.agent.session._capture_buffer) == 0
    assert stt._received_audio_bytes == 0

    # Complete disclosure via start() -> gate opens because consent=True and disclosure succeeded
    if carrier == "exotel":
        await runner.handle_ws_message(json.dumps({"event": "start", "start": {"call_sid": runner.call_sid, "stream_sid": "exo-s1"}}))
    await runner.start()
    assert runner.outbound_frames_sent > 0
    assert any('"event": "media"' in m for m in sent)
    assert runner.agent.session.disclosure_satisfied is True
    assert len(runner.agent.session._capture_buffer) == 0
    assert stt._received_audio_bytes == 0

    # Post-disclosure audio now flows to capture and STT
    runner._on_inbound_pcm16(pcm)
    await asyncio.sleep(0.05)
    assert len(runner.agent.session._capture_buffer) == 1
    assert stt._received_audio_bytes == len(pcm)
    await runner.close()


@pytest.mark.asyncio
async def test_phone_path_empty_disclosure_rejected_fail_closed() -> None:
    with pytest.raises(ConfigurationError):
        CarrierMediaSessionRunner(
            carrier="twilio",
            tenant_id="tenant-phone",
            agent_id="agent-phone",
            call_sid="call-empty-disc",
            websocket_sender=lambda _m: None,
            disclosure_message="",
        )


@pytest.mark.asyncio
async def test_phone_path_declined_consent_blocks_capture_and_stt_after_disclosure() -> None:
    stt = MockSTT()
    tts = _SlowDisclosureTTS(delay=0.0)
    runner = CarrierMediaSessionRunner(
        carrier="exotel",
        tenant_id="tenant-phone",
        agent_id="agent-phone",
        call_sid="call-declined-consent",
        websocket_sender=lambda _m: None,
        stt=stt,
        tts=tts,
        recording_consent_granted=False,
    )
    await runner.handle_ws_message(json.dumps({"event": "start", "start": {"call_sid": runner.call_sid, "stream_sid": "exo-s2"}}))
    await runner.start()
    assert runner.agent.session.disclosure_satisfied is True
    assert runner.agent.session.recording_consent_state == "PENDING"

    pcm = b"\x01\x02" * 160
    runner._on_inbound_pcm16(pcm)
    await asyncio.sleep(0.05)
    assert len(runner._inbound_queue) == 0
    assert len(runner.agent.session._capture_buffer) == 0
    assert stt._received_audio_bytes == 0
    await runner.close()


@pytest.mark.asyncio
async def test_phone_path_disclosure_failure_and_interruption_fail_closed() -> None:
    stt = MockSTT()
    tts_fail = _SlowDisclosureTTS(fail=True, delay=0.0)
    runner = CarrierMediaSessionRunner(
        carrier="twilio",
        tenant_id="tenant-phone",
        agent_id="agent-phone",
        call_sid="call-fail-disc",
        websocket_sender=lambda _m: None,
        stt=stt,
        tts=tts_fail,
        recording_consent_granted=True,
    )
    with pytest.raises(RuntimeError, match="DISCLOSURE_INTERRUPTED_OR_FAILED"):
        await runner.start()
    assert runner.is_closed is True
    assert runner.agent.session.disclosure_satisfied is False
    assert stt._received_audio_bytes == 0


@pytest.mark.asyncio
async def test_phone_path_concurrent_disclosure_cannot_open_gate_prematurely() -> None:
    tts = _SlowDisclosureTTS(delay=0.0)
    tts.wait_for_release = True
    runner = CarrierMediaSessionRunner(
        carrier="twilio",
        tenant_id="tenant-phone",
        agent_id="agent-phone",
        call_sid="call-concurrent-disc",
        websocket_sender=lambda _m: None,
        stt=MockSTT(),
        tts=tts,
        recording_consent_granted=True,
    )
    runner.agent.is_connected = True
    await runner.agent.session.start(defer_disclosure=True)
    out_task = asyncio.create_task(runner._outbound_pump_loop())
    runner._tasks = [out_task]
    t1 = asyncio.create_task(runner.agent.session.play_disclosure())
    await tts.started.wait()
    # Second concurrent play_disclosure() returns immediately without opening gate
    await runner.agent.session.play_disclosure()
    assert runner.agent.session.disclosure_satisfied is False
    tts.release.set()
    await t1
    assert runner.agent.session.disclosure_satisfied is True
    await runner.close()


@pytest.mark.asyncio
async def test_speak_authorization_blocks_ordinary_and_concurrent_speech_during_disclosure() -> None:
    tts = _SlowDisclosureTTS(delay=0.0)
    tts.wait_for_release = True
    events: List[Any] = []
    sess = VoiceSession(
        session_id="sess-speak-auth",
        tenant_id="tenant-a",
        agent_id="agent-a",
        stt=MockSTT(),
        tts=tts,
        disclosure_message="Legal disclosure message.",
        on_event=events.append,
    )
    await sess.start(defer_disclosure=True)

    # Start authorized disclosure
    disc_task = asyncio.create_task(sess.play_disclosure())
    await tts.started.wait()
    assert sess._disclosure_in_progress is True
    assert sess.disclosure_satisfied is False

    # 1. Direct ordinary speak() while disclosure is in progress must be blocked
    await sess.speak("Unauthorized direct speech")
    # 2. Agent reply attempted during disclosure must be blocked
    await sess.process_user_turn("Attempted turn during disclosure")
    assert tts.spoken_texts == ["Legal disclosure message."]
    assert sess.history == []

    # 3. Release disclosure -> completes -> subsequent ordinary speak() works
    tts.wait_for_release = False
    tts.release.set()
    await disc_task
    assert sess.disclosure_satisfied is True
    assert any(e.event_type == VoiceEventType.CONSENT_DISCLOSURE_PLAYED for e in events)

    await sess.speak("Authorized post-disclosure speech")
    assert tts.spoken_texts == ["Legal disclosure message.", "Authorized post-disclosure speech"]
    assert any("Authorized post-disclosure speech" in h["content"] for h in sess.history)

    # 4. Lease-fenced and terminated sessions block speak()
    sess._lease_fenced = True
    await sess.speak("Fenced speech")
    assert len(tts.spoken_texts) == 2
    sess._lease_fenced = False
    await sess.terminate(reason="DONE")
    await sess.speak("Terminated speech")
    assert len(tts.spoken_texts) == 2


@pytest.mark.asyncio
async def test_interrupted_and_truncated_disclosure_stay_closed() -> None:
    tts = _SlowDisclosureTTS(delay=0.0)
    tts.wait_for_release = True
    sess = VoiceSession(
        session_id="sess-trunc-disc",
        tenant_id="tenant-a",
        agent_id="agent-a",
        stt=MockSTT(),
        tts=tts,
        disclosure_message="Legal disclosure message.",
    )
    await sess.start(defer_disclosure=True)
    disc_task = asyncio.create_task(sess.play_disclosure())
    await tts.started.wait()
    await sess.handle_user_speech_start()
    tts.release.set()
    with pytest.raises(RuntimeError, match="DISCLOSURE_INTERRUPTED_OR_FAILED"):
        await disc_task
    assert sess.disclosure_satisfied is False
    assert sess.state == ConversationState.INTERRUPTED
    await sess.terminate(reason="CLEANUP")


@pytest.mark.asyncio
async def test_carrier_edge_handle_blocks_pre_disclosure_and_unconsented_audio() -> None:
    from src.telephony.carrier_edge import ActiveEdgeHandle, CarrierEgressGate

    async def _noop_send(_txt: str) -> None:
        return None

    gate = CarrierEgressGate(carrier="twilio", raw_sender=_noop_send)
    handle = ActiveEdgeHandle(
        tenant_id="tenant-edge",
        carrier="twilio",
        call_sid="CA_EDGE_1",
        edge_session_id="edge-1",
        fencing_generation=1,
        egress_gate=gate,
    )
    assert handle.disclosure_satisfied is False
    assert handle.recording_consent_granted is False
    assert handle.is_inbound_capture_permitted() is False

    # Disclosure alone without recording consent keeps gate closed
    handle.disclosure_satisfied = True
    assert handle.is_inbound_capture_permitted() is False

    # Both disclosure and recording consent open the gate
    handle.recording_consent_granted = True
    assert handle.is_inbound_capture_permitted() is True

    # Revoking egress or consent closes the gate
    handle.recording_consent_granted = False
    assert handle.is_inbound_capture_permitted() is False


@pytest.mark.asyncio
async def test_empty_and_truncated_tts_cannot_open_disclosure_gate() -> None:
    from src.speech.base import BaseTTS, TTSAudioChunk

    class _EmptyTTS(BaseTTS):
        async def initialize(self) -> None:
            return None

        async def synthesize_stream(self, text: str):
            if False:
                yield TTSAudioChunk(audio_bytes=b"", sample_rate=16000, is_final=True)

        async def interrupt(self) -> None:
            return None

        async def close(self) -> None:
            return None

    class _TruncatedNonFinalTTS(BaseTTS):
        async def initialize(self) -> None:
            return None

        async def synthesize_stream(self, text: str):
            yield TTSAudioChunk(audio_bytes=b"\x01\x02" * 80, sample_rate=16000, is_final=False)

        async def interrupt(self) -> None:
            return None

        async def close(self) -> None:
            return None

    for bad_tts in (_EmptyTTS(), _TruncatedNonFinalTTS()):
        sess = VoiceSession(
            session_id="sess-bad-tts",
            tenant_id="tenant-a",
            agent_id="agent-a",
            stt=MockSTT(),
            tts=bad_tts,
            disclosure_message="Legal disclosure message.",
        )
        await sess.start(defer_disclosure=True)
        with pytest.raises(RuntimeError, match="DISCLOSURE_INTERRUPTED_OR_FAILED"):
            await sess.play_disclosure()
        assert sess.disclosure_satisfied is False
        await sess.terminate(reason="CLEANUP")


@pytest.mark.asyncio
async def test_livekit_speak_text_to_room_blocked_until_disclosure_satisfied() -> None:
    from src.core.livekit_agent import LiveKitVoiceAgent

    spoken_chunks: List[bytes] = []

    class _FakeAudioSource:
        async def capture_frame(self, _frame: Any) -> None:
            return None

        def clear_queue(self) -> None:
            return None

    tts = MockTTS()
    agent = LiveKitVoiceAgent(
        room_name="nexus-voice-tenant-a-room1",
        participant_identity="nexus-agent-test",
        tenant_id="tenant-a",
        agent_id="agent-a",
        stt=MockSTT(),
        tts=tts,
        disclosure_message="Legal disclosure message.",
        on_agent_audio_chunk=lambda b, _r: spoken_chunks.append(b),
    )
    agent.is_connected = True
    agent.audio_source = _FakeAudioSource()
    assert agent.publication_gate.is_open is True
    await agent.session.start(defer_disclosure=True)

    # Blocked before disclosure completes
    await agent.speak_text_to_room("Unauthorized room speech")
    assert spoken_chunks == []

    # Allowed after disclosure succeeds
    await agent.session.play_disclosure()
    await agent.speak_text_to_room("Authorized room speech")
    assert len(spoken_chunks) > 0
    await agent.session.terminate(reason="CLEANUP")


@pytest.mark.asyncio
async def test_child_task_cannot_inherit_disclosure_speak_auth_and_cancel_propagates() -> None:
    tts = _SlowDisclosureTTS(delay=0.05)
    child_tasks: List[asyncio.Task[Any]] = []
    sess_holder: List[VoiceSession] = []

    def _on_event(evt: Any) -> None:
        if evt.event_type.value == "audio.output_chunk" and sess_holder and not child_tasks:
            child_tasks.append(asyncio.create_task(sess_holder[0].speak("Child task hijack")))

    sess = VoiceSession(
        session_id="sess-child-auth",
        tenant_id="tenant-a",
        agent_id="agent-a",
        stt=MockSTT(),
        tts=tts,
        disclosure_message="Legal disclosure message.",
        on_event=_on_event,
    )
    sess_holder.append(sess)
    await sess.start(defer_disclosure=True)
    await sess.play_disclosure()
    if child_tasks:
        await asyncio.gather(*child_tasks)
    assert "Child task hijack" not in tts.spoken_texts
    await sess.terminate(reason="CLEANUP")

    # External cancellation propagates CancelledError and leaves gate closed
    tts2 = _SlowDisclosureTTS(delay=0.0)
    tts2.wait_for_release = True
    sess2 = VoiceSession(
        session_id="sess-cancel-prop",
        tenant_id="tenant-a",
        agent_id="agent-a",
        stt=MockSTT(),
        tts=tts2,
        disclosure_message="Legal disclosure message.",
    )
    await sess2.start(defer_disclosure=True)
    task = asyncio.create_task(sess2.play_disclosure())
    await tts2.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sess2.disclosure_satisfied is False
    assert sess2._speak_task is None
    await sess2.terminate(reason="CLEANUP")


def test_server_carrier_ws_accepts_before_runner_start() -> None:
    import inspect
    from src.web import server as web_server

    src = inspect.getsource(web_server.create_control_plane_app)
    accept_idx = src.index("await websocket.accept()")
    start_idx = src.index("await runner.start()")
    assert accept_idx < start_idx


@pytest.mark.asyncio
async def test_livekit_fail_closed_on_missing_or_raising_disclosure_state() -> None:
    from src.core.livekit_agent import LiveKitVoiceAgent

    spoken_chunks: List[bytes] = []

    class _FakeAudioSource:
        async def capture_frame(self, _frame: Any) -> None:
            return None

        def clear_queue(self) -> None:
            return None

    class _MissingAttrSession:
        tts = MockTTS()
        state = ConversationState.LISTENING

    class _RaisingAttrSession:
        tts = MockTTS()
        state = ConversationState.LISTENING

        @property
        def disclosure_satisfied(self) -> bool:
            raise RuntimeError("broken session state")

    agent = LiveKitVoiceAgent(
        room_name="nexus-voice-tenant-a-failclosed",
        participant_identity="nexus-agent-test",
        tenant_id="tenant-a",
        agent_id="agent-a",
        stt=MockSTT(),
        tts=MockTTS(),
        disclosure_message="Legal disclosure message.",
        on_agent_audio_chunk=lambda b, _r: spoken_chunks.append(b),
    )
    agent.is_connected = True
    agent.audio_source = _FakeAudioSource()

    for bad_session in (None, _MissingAttrSession(), _RaisingAttrSession()):
        agent.session = bad_session  # type: ignore[assignment]
        assert agent._is_disclosure_satisfied() is False
        await agent.speak_text_to_room("Must be blocked")
        assert spoken_chunks == []


@pytest.mark.asyncio
async def test_carrier_edge_rejects_malformed_consent_gate_and_resets_on_disconnect() -> None:
    from src.telephony.carrier_edge import ActiveEdgeHandle, CarrierEgressGate

    async def _noop_send(_txt: str) -> None:
        return None

    gate = CarrierEgressGate(carrier="twilio", raw_sender=_noop_send)
    handle = ActiveEdgeHandle(
        tenant_id="tenant-edge",
        carrier="twilio",
        call_sid="CA_EDGE_MALFORMED",
        edge_session_id="edge-malformed",
        fencing_generation=1,
        egress_gate=gate,
    )
    # Valid open first
    assert handle.apply_consent_gate_message({"disclosure_satisfied": True, "recording_consent_granted": True}) is True
    assert handle.is_inbound_capture_permitted() is True

    # Malformed string "false" (truthy in Python) must fail closed, not grant!
    for bad_msg in (
        {"disclosure_satisfied": "false", "recording_consent_granted": True},
        {"disclosure_satisfied": True, "recording_consent_granted": "false"},
        {"disclosure_satisfied": 1, "recording_consent_granted": 1},
        {"disclosure_satisfied": True},
        "not-a-dict",
    ):
        assert handle.apply_consent_gate_message(bad_msg) is False
        assert handle.disclosure_satisfied is False
        assert handle.recording_consent_granted is False
        assert handle.is_inbound_capture_permitted() is False


@pytest.mark.asyncio
async def test_tts_partial_stream_error_teardown_and_repeated_disclosure() -> None:
    from src.speech.base import BaseTTS, TTSAudioChunk

    class _ErrorAfterPartialTTS(BaseTTS):
        async def initialize(self) -> None:
            return None

        async def synthesize_stream(self, text: str):
            yield TTSAudioChunk(audio_bytes=b"\x01\x02" * 80, sample_rate=16000, is_final=False)
            raise ConnectionError("TTS stream dropped")

        async def interrupt(self) -> None:
            return None

        async def close(self) -> None:
            return None

    sess_err = VoiceSession(
        session_id="sess-partial-err",
        tenant_id="tenant-a",
        agent_id="agent-a",
        stt=MockSTT(),
        tts=_ErrorAfterPartialTTS(),
        disclosure_message="Legal disclosure message.",
    )
    await sess_err.start(defer_disclosure=True)
    with pytest.raises(RuntimeError, match="DISCLOSURE_INTERRUPTED_OR_FAILED"):
        await sess_err.play_disclosure()
    assert sess_err.disclosure_satisfied is False
    await sess_err.terminate(reason="CLEANUP")

    # Teardown while disclosure is active leaves gate closed
    tts_slow = _SlowDisclosureTTS(delay=0.0)
    tts_slow.wait_for_release = True
    sess_td = VoiceSession(
        session_id="sess-teardown",
        tenant_id="tenant-a",
        agent_id="agent-a",
        stt=MockSTT(),
        tts=tts_slow,
        disclosure_message="Legal disclosure message.",
    )
    await sess_td.start(defer_disclosure=True)
    disc_task = asyncio.create_task(sess_td.play_disclosure())
    await tts_slow.started.wait()
    await sess_td.terminate(reason="CALLER_HANGUP")
    tts_slow.release.set()
    with pytest.raises(RuntimeError, match="DISCLOSURE_INTERRUPTED_OR_FAILED"):
        await disc_task
    assert sess_td.disclosure_satisfied is False

    # Repeated disclosure attempt after success is idempotent (speaks once)
    tts_ok = MockTTS()
    sess_rep = VoiceSession(
        session_id="sess-repeat",
        tenant_id="tenant-a",
        agent_id="agent-a",
        stt=MockSTT(),
        tts=tts_ok,
        disclosure_message="Legal disclosure message.",
    )
    await sess_rep.start(defer_disclosure=True)
    await sess_rep.play_disclosure()
    await sess_rep.play_disclosure()
    assert sess_rep.disclosure_satisfied is True
    assert sess_rep.history == []
