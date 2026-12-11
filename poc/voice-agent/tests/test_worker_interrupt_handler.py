"""Offline unit tests for livekit_worker DataChannel interrupt handler safeguards."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any, List, Optional

import pytest

from src.core.livekit_agent import LiveKitVoiceAgent
from src.core.livekit_worker import build_interrupt_data_handler
from src.core.session import ConversationState
from src.speech.mock_speech import MockSTT, MockTTS


@dataclass
class _FakeParticipant:
    identity: str


@dataclass
class _FakePacket:
    data: Any
    participant: Optional[Any]


class _FakeLocalParticipant:
    def __init__(self) -> None:
        self.published: List[bytes] = []

    async def publish_data(self, data: bytes, reliable: bool = True) -> None:
        self.published.append(data)


class _FakeRoom:
    def __init__(self, local_identity: str = "nexus-agent-test1234") -> None:
        self.local_participant = _FakeLocalParticipant()
        self._identity = local_identity

    def isconnected(self) -> bool:
        return True


class _FakeAudioSource:
    """Minimal AudioSource so disclosure audio has a real (fake) transport.

    D.6.3 C-001: _deliver_tts_chunk now fails closed when no transport is
    configured instead of silently counting generated audio as delivered.
    Production agents always initialize a real AudioSource before start();
    this harness mirrors that instead of relying on the old silent return.
    """

    def __init__(self) -> None:
        self.frames: List[Any] = []

    async def capture_frame(self, frame: Any) -> None:
        self.frames.append(frame)

    def clear_queue(self) -> None:
        return None


def _make_agent(room: _FakeRoom) -> LiveKitVoiceAgent:
    agent = LiveKitVoiceAgent(
        room_name="nexus-voice-tenant-test-sess1",
        participant_identity="nexus-agent-test1234",
        tenant_id="tenant-test",
        agent_id="agent-test",
        stt=MockSTT(),
        tts=MockTTS(),
    )
    agent.room = room
    agent.audio_source = _FakeAudioSource()
    agent.is_connected = True
    return agent


@pytest.mark.asyncio
async def test_valid_caller_interrupt_triggers_handler_and_sends_barge_in_ack() -> None:
    room = _FakeRoom()
    agent = _make_agent(room)
    await agent.session.start()

    calls = 0
    orig = agent.handle_user_speech_detected

    async def _wrapped() -> None:
        nonlocal calls
        calls += 1
        await orig()

    agent.handle_user_speech_detected = _wrapped  # type: ignore[method-assign]

    tasks: List[asyncio.Task[Any]] = []
    on_data, bind_caller = build_interrupt_data_handler(
        agent=agent,
        local_identity="nexus-agent-test1234",
        task_scheduler=lambda coro: tasks.append(asyncio.create_task(coro)) or tasks[-1],
    )
    bind_caller(_FakeParticipant("caller-1"))

    on_data(_FakePacket(data=json.dumps({"event": "interrupt"}).encode("utf-8"), participant=_FakeParticipant("caller-1")))
    assert len(tasks) == 1
    await asyncio.gather(*tasks)

    assert calls == 1
    assert len(room.local_participant.published) == 1
    ack = json.loads(room.local_participant.published[0].decode("utf-8"))
    assert ack["event"] == "barge_in"


@pytest.mark.asyncio
async def test_interrupt_from_other_participant_is_ignored() -> None:
    room = _FakeRoom()
    agent = _make_agent(room)
    tasks: List[asyncio.Task[Any]] = []
    on_data, bind_caller = build_interrupt_data_handler(
        agent=agent,
        local_identity="nexus-agent-test1234",
        task_scheduler=lambda coro: tasks.append(asyncio.create_task(coro)) or tasks[-1],
    )
    bind_caller(_FakeParticipant("caller-1"))
    bind_caller(_FakeParticipant("eavesdropper-2"))

    on_data(_FakePacket(data=json.dumps({"event": "interrupt"}).encode("utf-8"), participant=_FakeParticipant("eavesdropper-2")))
    assert tasks == []
    assert room.local_participant.published == []


@pytest.mark.asyncio
async def test_interrupt_from_agent_or_local_participant_is_ignored() -> None:
    room = _FakeRoom()
    agent = _make_agent(room)
    tasks: List[asyncio.Task[Any]] = []
    on_data, _ = build_interrupt_data_handler(
        agent=agent,
        local_identity="nexus-agent-test1234",
        caller_identity="caller-1",
        task_scheduler=lambda coro: tasks.append(asyncio.create_task(coro)) or tasks[-1],
    )

    on_data(_FakePacket(data=json.dumps({"event": "interrupt"}).encode("utf-8"), participant=_FakeParticipant("nexus-agent-test1234")))
    on_data(_FakePacket(data=json.dumps({"event": "interrupt"}).encode("utf-8"), participant=_FakeParticipant("nexus-agent-other")))
    on_data(_FakePacket(data=json.dumps({"event": "interrupt"}).encode("utf-8"), participant=None))
    assert tasks == []


@pytest.mark.asyncio
async def test_malformed_wrong_event_and_oversize_payloads_ignored() -> None:
    room = _FakeRoom()
    agent = _make_agent(room)
    tasks: List[asyncio.Task[Any]] = []
    on_data, _ = build_interrupt_data_handler(
        agent=agent,
        local_identity="nexus-agent-test1234",
        caller_identity="caller-1",
        task_scheduler=lambda coro: tasks.append(asyncio.create_task(coro)) or tasks[-1],
    )
    caller = _FakeParticipant("caller-1")

    on_data(_FakePacket(data=b"{not-json", participant=caller))
    on_data(_FakePacket(data=b"\xff\xfe\xfd", participant=caller))
    on_data(_FakePacket(data=json.dumps(["interrupt"]).encode("utf-8"), participant=caller))
    on_data(_FakePacket(data=json.dumps({"event": "other"}).encode("utf-8"), participant=caller))
    oversize = json.dumps({"event": "interrupt", "pad": "x" * 2048}).encode("utf-8")
    on_data(_FakePacket(data=oversize, participant=caller))
    assert tasks == []


@pytest.mark.asyncio
async def test_burst_over_rate_limit_drops_excess_and_recovers_after_window() -> None:
    room = _FakeRoom()
    agent = _make_agent(room)
    await agent.session.start()

    now = 100.0
    tasks: List[asyncio.Task[Any]] = []
    on_data, _ = build_interrupt_data_handler(
        agent=agent,
        local_identity="nexus-agent-test1234",
        caller_identity="caller-1",
        clock=lambda: now,
        task_scheduler=lambda coro: tasks.append(asyncio.create_task(coro)) or tasks[-1],
    )
    caller = _FakeParticipant("caller-1")
    pkt = _FakePacket(data=json.dumps({"event": "interrupt"}).encode("utf-8"), participant=caller)

    for _ in range(8):
        on_data(pkt)
    assert len(tasks) == 5

    now += 1.05
    on_data(pkt)
    assert len(tasks) == 6
    await asyncio.gather(*tasks)


@pytest.mark.asyncio
async def test_handler_exception_does_not_propagate() -> None:
    room = _FakeRoom()
    agent = _make_agent(room)

    async def _boom() -> None:
        raise RuntimeError("simulated handler failure")

    agent.handle_user_speech_detected = _boom  # type: ignore[method-assign]
    tasks: List[asyncio.Task[Any]] = []
    on_data, _ = build_interrupt_data_handler(
        agent=agent,
        local_identity="nexus-agent-test1234",
        caller_identity="caller-1",
        task_scheduler=lambda coro: tasks.append(asyncio.create_task(coro)) or tasks[-1],
    )

    class _BadPacket:
        @property
        def participant(self) -> Any:
            raise RuntimeError("bad packet")

    on_data(_BadPacket())  # must not raise
    on_data(_FakePacket(data=json.dumps({"event": "interrupt"}).encode("utf-8"), participant=_FakeParticipant("caller-1")))
    assert len(tasks) == 1
    await asyncio.gather(*tasks)  # must not raise


@pytest.mark.asyncio
async def test_interrupt_while_idle_is_safe_and_idempotent() -> None:
    room = _FakeRoom()
    agent = _make_agent(room)
    await agent.session.start()
    agent.session.state = ConversationState.LISTENING

    tasks: List[asyncio.Task[Any]] = []
    on_data, _ = build_interrupt_data_handler(
        agent=agent,
        local_identity="nexus-agent-test1234",
        caller_identity="caller-1",
        task_scheduler=lambda coro: tasks.append(asyncio.create_task(coro)) or tasks[-1],
    )

    on_data(_FakePacket(data=json.dumps({"event": "interrupt"}).encode("utf-8"), participant=_FakeParticipant("caller-1")))
    await asyncio.gather(*tasks)
    assert agent.session.state == ConversationState.LISTENING
    assert len(room.local_participant.published) == 1


@pytest.mark.asyncio
async def test_rapid_back_to_back_interrupts_and_task_reference_release() -> None:
    room = _FakeRoom()
    agent = _make_agent(room)
    await agent.session.start()

    tracked: set[Any] = set()
    on_data, _ = build_interrupt_data_handler(
        agent=agent,
        local_identity="nexus-agent-test1234",
        caller_identity="caller-1",
        active_tasks=tracked,
    )
    caller = _FakeParticipant("caller-1")
    pkt = _FakePacket(data=json.dumps({"event": "interrupt"}).encode("utf-8"), participant=caller)

    on_data(pkt)
    on_data(pkt)
    assert len(tracked) == 2

    await asyncio.gather(*list(tracked))
    await asyncio.sleep(0)
    assert len(tracked) == 0
    assert agent.session.state == ConversationState.LISTENING
    assert len(room.local_participant.published) == 2


@pytest.mark.asyncio
async def test_scheduler_exception_closes_coroutine_without_warning(recwarn: Any) -> None:
    room = _FakeRoom()
    agent = _make_agent(room)

    def _failing_scheduler(coro: Any) -> Any:
        raise RuntimeError("scheduler down")

    on_data, _ = build_interrupt_data_handler(
        agent=agent,
        local_identity="nexus-agent-test1234",
        caller_identity="caller-1",
        task_scheduler=_failing_scheduler,
    )
    on_data(_FakePacket(data=json.dumps({"event": "interrupt"}).encode("utf-8"), participant=_FakeParticipant("caller-1")))
    import gc
    gc.collect()
    unawaited = [w for w in recwarn if issubclass(w.category, RuntimeWarning) and "never awaited" in str(w.message)]
    assert unawaited == []


@pytest.mark.asyncio
async def test_deferred_disclosure_plays_once_after_explicit_trigger() -> None:
    room = _FakeRoom()
    events: List[str] = []
    agent = LiveKitVoiceAgent(
        room_name="nexus-voice-tenant-test-sess2",
        participant_identity="nexus-agent-test1234",
        tenant_id="tenant-test",
        agent_id="agent-test",
        stt=MockSTT(),
        tts=MockTTS(),
        disclosure_message="Recording disclosure test message.",
        on_event=lambda ev: events.append(str(getattr(ev, "event_type", ev))),
    )
    agent.room = room

    await agent.connect_and_start(defer_disclosure=True)
    assert not any("CONSENT_DISCLOSURE_PLAYED" in e for e in events)

    await agent.session.play_disclosure()
    disclosure_events = [e for e in events if "CONSENT_DISCLOSURE_PLAYED" in e]
    assert len(disclosure_events) == 1

    # Idempotent: second call does not replay disclosure
    await agent.session.play_disclosure()
    disclosure_events_after = [e for e in events if "CONSENT_DISCLOSURE_PLAYED" in e]
    assert len(disclosure_events_after) == 1
    await agent.disconnect()


@pytest.mark.asyncio
async def test_deferred_disclosure_failure_disconnects_and_is_visible() -> None:
    from src.core.livekit_worker import execute_deferred_disclosure

    room = _FakeRoom()
    events: List[str] = []
    agent = LiveKitVoiceAgent(
        room_name="nexus-voice-tenant-test-sess3",
        participant_identity="nexus-agent-test1234",
        tenant_id="tenant-test",
        agent_id="agent-test",
        stt=MockSTT(),
        tts=MockTTS(),
        disclosure_message="Recording disclosure test message.",
        on_event=lambda ev: events.append(str(getattr(ev, "event_type", ev))),
    )
    agent.room = room
    await agent.connect_and_start(defer_disclosure=True)

    async def _failing_speak(_text: str) -> None:
        raise RuntimeError("tts synthesis failed")

    agent.session.speak = _failing_speak  # type: ignore[method-assign]
    failures: List[BaseException] = []

    await execute_deferred_disclosure(agent, on_failure=failures.append)

    assert len(failures) == 1
    assert not any("CONSENT_DISCLOSURE_PLAYED" in e for e in events)
    assert agent.session._disclosure_played is False
    assert agent._disconnected is True
    assert agent.publication_gate.is_open is False


@pytest.mark.asyncio
async def test_deferred_disclosure_waits_for_subscription_and_deduplicates_concurrent_calls() -> None:
    from src.core.livekit_worker import execute_deferred_disclosure

    room = _FakeRoom()
    events: List[str] = []
    order: List[str] = []
    agent = LiveKitVoiceAgent(
        room_name="nexus-voice-tenant-test-sess4",
        participant_identity="nexus-agent-test1234",
        tenant_id="tenant-test",
        agent_id="agent-test",
        stt=MockSTT(),
        tts=MockTTS(),
        disclosure_message="Recording disclosure test message.",
        on_event=lambda ev: events.append(str(getattr(ev, "event_type", ev))),
    )
    agent.room = room
    await agent.connect_and_start(defer_disclosure=True)

    orig_speak = agent.session.speak

    async def _tracked_speak(text: str) -> None:
        order.append("speak")
        await asyncio.sleep(0.02)
        await orig_speak(text)

    agent.session.speak = _tracked_speak  # type: ignore[method-assign]

    class _FakePub:
        async def wait_for_subscription(self) -> None:
            order.append("subscribed")

    await asyncio.gather(
        execute_deferred_disclosure(agent, track_publication=_FakePub()),
        agent.session.play_disclosure(),
    )
    assert order == ["subscribed", "speak"]
    assert sum(1 for e in events if "CONSENT_DISCLOSURE_PLAYED" in e) == 1
    await agent.disconnect()


@pytest.mark.asyncio
async def test_deferred_disclosure_subscription_timeout_fails_closed() -> None:
    from src.core.livekit_worker import execute_deferred_disclosure

    room = _FakeRoom()
    agent = LiveKitVoiceAgent(
        room_name="nexus-voice-tenant-test-sess5",
        participant_identity="nexus-agent-test1234",
        tenant_id="tenant-test",
        agent_id="agent-test",
        stt=MockSTT(),
        tts=MockTTS(),
        disclosure_message="Recording disclosure test message.",
    )
    agent.room = room
    await agent.connect_and_start(defer_disclosure=True)

    class _NeverSubscribesPub:
        async def wait_for_subscription(self) -> None:
            await asyncio.sleep(5.0)

    failures: List[BaseException] = []
    await execute_deferred_disclosure(
        agent,
        track_publication=_NeverSubscribesPub(),
        subscription_timeout_sec=0.05,
        on_failure=failures.append,
    )
    assert len(failures) == 1
    assert isinstance(failures[0], asyncio.TimeoutError)
    assert agent._disconnected is True
    assert agent.publication_gate.is_open is False
    assert agent.session.disclosure_satisfied is False


@pytest.mark.asyncio
async def test_pre_disclosure_inbound_audio_blocked_until_disclosure_completes() -> None:
    from livekit import rtc

    room = _FakeRoom()
    stt = MockSTT()
    vad_pushes: List[Any] = []

    class _FakeVadStream:
        def push_frame(self, frame: Any) -> None:
            vad_pushes.append(frame)

    agent = LiveKitVoiceAgent(
        room_name="nexus-voice-tenant-test-sess6",
        participant_identity="nexus-agent-test1234",
        tenant_id="tenant-test",
        agent_id="agent-test",
        stt=stt,
        tts=MockTTS(),
        disclosure_message="Recording disclosure test message.",
    )
    agent.room = room
    agent.session.recording_consent_state = "GRANTED"
    agent.session.recording_suppressed = False
    await agent.connect_and_start(defer_disclosure=True)
    agent.vad_stream = _FakeVadStream()

    pcm = b"\x01\x02" * 160
    frame = rtc.AudioFrame(data=pcm, sample_rate=16000, num_channels=1, samples_per_channel=160)

    # Caller joined before disclosure; inbound audio arrives while disclosure is pending
    assert agent.session.disclosure_satisfied is False
    await agent.push_audio_frame(frame)
    await agent.session.handle_user_audio_chunk(pcm)
    assert len(agent.session._capture_buffer) == 0
    assert stt._received_audio_bytes == 0
    assert len(vad_pushes) == 0

    # Disclosure succeeds -> gate opens -> subsequent audio is captured and processed
    await agent.session.play_disclosure()
    assert agent.session.disclosure_satisfied is True
    await agent.push_audio_frame(frame)
    assert len(agent.session._capture_buffer) == 1
    assert stt._received_audio_bytes == len(pcm)
    assert len(vad_pushes) == 1
    await agent.disconnect()


@pytest.mark.asyncio
async def test_caller_disconnect_during_disclosure_keeps_gate_closed() -> None:
    from src.core.livekit_worker import execute_deferred_disclosure

    room = _FakeRoom()
    stt = MockSTT()
    agent = LiveKitVoiceAgent(
        room_name="nexus-voice-tenant-test-sess7",
        participant_identity="nexus-agent-test1234",
        tenant_id="tenant-test",
        agent_id="agent-test",
        stt=stt,
        tts=MockTTS(),
        disclosure_message="Recording disclosure test message.",
    )
    agent.room = room
    await agent.connect_and_start(defer_disclosure=True)

    started = asyncio.Event()

    async def _slow_speak(_text: str) -> None:
        started.set()
        await asyncio.sleep(5.0)

    agent.session.speak = _slow_speak  # type: ignore[method-assign]
    task = asyncio.create_task(execute_deferred_disclosure(agent))
    await started.wait()

    # Duplicate call while in progress must not open the gate early
    await agent.session.play_disclosure()
    assert agent.session.disclosure_satisfied is False

    # Simulate caller disconnecting during disclosure (cancels task and disconnects agent)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await agent.disconnect(reason="CALLER_DISCONNECTED")

    await agent.session.handle_user_audio_chunk(b"\x01\x02" * 160)
    assert agent.session.disclosure_satisfied is False
    assert len(agent.session._capture_buffer) == 0
    assert stt._received_audio_bytes == 0


@pytest.mark.asyncio
async def test_pre_disclosure_frames_discarded_not_replayed_and_transcript_storage_blocked() -> None:
    from livekit import rtc

    room = _FakeRoom()
    stt = MockSTT()
    agent = LiveKitVoiceAgent(
        room_name="nexus-voice-tenant-test-sess8",
        participant_identity="nexus-agent-test1234",
        tenant_id="tenant-test",
        agent_id="agent-test",
        stt=stt,
        tts=MockTTS(),
        disclosure_message="Recording disclosure test message.",
    )
    agent.room = room
    agent.session.recording_consent_state = "GRANTED"
    agent.session.recording_suppressed = False
    await agent.connect_and_start(defer_disclosure=True)

    pcm = b"\x01\x02" * 160
    frame = rtc.AudioFrame(data=pcm, sample_rate=16000, num_channels=1, samples_per_channel=160)

    # Concurrent pre-disclosure frames + injected transcript must all be discarded/blocked
    await asyncio.gather(*[agent.push_audio_frame(frame) for _ in range(5)])
    stt.inject_transcript("pre-disclosure secret utterance", is_final=True, end_of_turn=False)
    await asyncio.sleep(0.05)
    await agent.session.process_user_turn("pre-disclosure direct turn")

    assert len(agent.session._capture_buffer) == 0
    assert stt._received_audio_bytes == 0
    assert agent.session.history == []

    # After disclosure succeeds, pre-disclosure frames are NOT replayed
    await agent.session.play_disclosure()
    assert len(agent.session._capture_buffer) == 0
    assert stt._received_audio_bytes == 0
    assert agent.session.history == []

    # Independent recording_consent_state remains enforced after disclosure
    await agent.session.revoke_recording_consent(provenance="TEST_REVOCATION")
    await agent.push_audio_frame(frame)
    assert len(agent.session._capture_buffer) == 0
    assert stt._received_audio_bytes == len(pcm)

    # Terminated session cannot be restarted
    await agent.disconnect()
    with pytest.raises(RuntimeError):
        await agent.session.start(defer_disclosure=True)


@pytest.mark.asyncio
async def test_interrupt_during_disclosure_ignored_and_truncated_disclosure_fails_closed() -> None:
    """
    Mutation that breaks this test:
    - Removing the pre-disclosure guard in build_interrupt_data_handler() allows
      DataChannel interrupts to schedule handle_user_speech_detected() during disclosure.
    - Removing the _last_speak_completed check in VoiceSession.play_disclosure()
      allows an interrupted speak() to mark _disclosure_played=True.
    """
    from src.core.livekit_worker import build_interrupt_data_handler, execute_deferred_disclosure

    room = _FakeRoom()
    agent = LiveKitVoiceAgent(
        room_name="nexus-voice-tenant-test-sess9",
        participant_identity="nexus-agent-test1234",
        tenant_id="tenant-test",
        agent_id="agent-test",
        stt=MockSTT(),
        tts=MockTTS(),
        disclosure_message="Recording disclosure test message.",
    )
    agent.room = room
    await agent.connect_and_start(defer_disclosure=True)

    # 1. DataChannel interrupt while disclosure is pending/in-progress is ignored
    scheduled: List[Any] = []
    on_data_received, _ = build_interrupt_data_handler(
        agent=agent,
        local_identity="nexus-agent-test1234",
        caller_identity="caller-1",
        task_scheduler=lambda coro: scheduled.append(coro) or None,
    )
    on_data_received(
        _FakePacket(
            data=json.dumps({"event": "interrupt"}).encode("utf-8"),
            participant=_FakeParticipant(identity="caller-1"),
        )
    )
    assert scheduled == []

    # 2. If speak() is interrupted/truncated mid-disclosure, play_disclosure() fails closed
    async def _interrupted_speak(_text: str) -> None:
        agent.session._last_speak_completed = False
        agent.session.state = agent.session.state.INTERRUPTED

    agent.session.speak = _interrupted_speak  # type: ignore[method-assign]
    failures: List[BaseException] = []
    await execute_deferred_disclosure(agent, on_failure=failures.append)
    assert len(failures) == 1
    assert agent.session.disclosure_satisfied is False
    assert agent._disconnected is True


@pytest.mark.asyncio
async def test_interrupt_after_disclosure_satisfaction_still_works() -> None:
    """
    Mutation that breaks this test:
    - Inverting or over-blocking the disclosure_satisfied check in
      build_interrupt_data_handler() drops valid interrupts after disclosure.
    """
    from src.core.livekit_worker import build_interrupt_data_handler

    room = _FakeRoom()
    agent = LiveKitVoiceAgent(
        room_name="nexus-voice-tenant-test-sess10",
        participant_identity="nexus-agent-test1234",
        tenant_id="tenant-test",
        agent_id="agent-test",
        stt=MockSTT(),
        tts=MockTTS(),
        disclosure_message="Recording disclosure test message.",
    )
    agent.room = room
    await agent.connect_and_start(defer_disclosure=True)
    await agent.session.play_disclosure()
    assert agent.session.disclosure_satisfied is True

    dispatched: List[asyncio.Task[Any]] = []
    on_data_received, _ = build_interrupt_data_handler(
        agent=agent,
        local_identity="nexus-agent-test1234",
        caller_identity="caller-1",
        task_scheduler=lambda coro: (t := asyncio.create_task(coro), dispatched.append(t))[0],
    )
    on_data_received(
        _FakePacket(
            data=json.dumps({"event": "interrupt"}).encode("utf-8"),
            participant=_FakeParticipant(identity="caller-1"),
        )
    )
    assert len(dispatched) == 1
    await asyncio.gather(*dispatched)
    await agent.disconnect()


@pytest.mark.asyncio
async def test_direct_disclosure_task_cancellation_tears_down_session() -> None:
    """
    Mutation that breaks this test:
    - Catching only Exception (instead of BaseException/CancelledError) in
      execute_deferred_disclosure() leaves the session connected without calling
      on_failure or disconnecting when cancelled directly.
    """
    from src.core.livekit_worker import execute_deferred_disclosure

    room = _FakeRoom()
    agent = LiveKitVoiceAgent(
        room_name="nexus-voice-tenant-test-sess11",
        participant_identity="nexus-agent-test1234",
        tenant_id="tenant-test",
        agent_id="agent-test",
        stt=MockSTT(),
        tts=MockTTS(),
        disclosure_message="Recording disclosure test message.",
    )
    agent.room = room
    await agent.connect_and_start(defer_disclosure=True)

    started = asyncio.Event()

    async def _slow_speak(_text: str) -> None:
        started.set()
        await asyncio.sleep(5.0)

    agent.session.speak = _slow_speak  # type: ignore[method-assign]
    failures: List[BaseException] = []
    task = asyncio.create_task(execute_deferred_disclosure(agent, on_failure=failures.append))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(failures) == 1
    assert isinstance(failures[0], asyncio.CancelledError)
    assert agent._disconnected is True
    assert agent.session.disclosure_satisfied is False
