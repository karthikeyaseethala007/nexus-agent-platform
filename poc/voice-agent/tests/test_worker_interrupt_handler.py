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
