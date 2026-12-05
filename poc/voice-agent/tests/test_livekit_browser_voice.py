"""Integration test for LiveKit voice agent session lifecycle, turn detection, and barge-in."""

import asyncio
import json
import httpx
import pytest

from src.core.events import VoiceEventType
from src.core.livekit_agent import LiveKitVoiceAgent
from src.core.model_manager import ExecutionMode, ModelManager
from src.core.pricing_catalogue import PricingCatalogue
from src.core.session import ConversationState
from src.speech.mock_speech import MockSTT, MockTTS


@pytest.mark.asyncio
async def test_livekit_voice_agent_lifecycle_and_turn_taking():
    events = []
    seen_requests = []

    def on_event(event):
        events.append(event)

    def _mock_openrouter(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_requests.append(
            {
                "model": body.get("model"),
                "auth": request.headers.get("authorization"),
                "messages": body.get("messages"),
            }
        )
        return httpx.Response(
            200,
            headers={"x-request-id": f"req-browser-voice-{len(seen_requests)}"},
            json={
                "id": f"gen-browser-voice-{len(seen_requests)}",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Our support team is available today from 9 AM to 6 PM.",
                        }
                    }
                ],
                "usage": {"prompt_tokens": 18, "completion_tokens": 12, "total_tokens": 30},
            },
        )

    mm = ModelManager(
        execution_mode=ExecutionMode.LIVE_ONLY,
        pricing_catalogue=PricingCatalogue(),
        central_openrouter_key_resolver=lambda: "sk-or-test-browser-voice-key",
        openrouter_http_transport=httpx.MockTransport(_mock_openrouter),
    )

    stt = MockSTT()
    tts = MockTTS()

    agent = LiveKitVoiceAgent(
        room_name="test-room-101",
        participant_identity="caller-alice",
        tenant_id="tenant-demo",
        agent_id="nexus-support",
        stt=stt,
        tts=tts,
        system_prompt="Helpful assistant",
        disclosure_message="Hello, I am the Nexus AI assistant.",
        model_manager=mm,
        model_id="openai/gpt-4o-mini",
        credential_mode="CENTRAL",
        on_event=on_event,
    )

    # 1. Connect and start
    await agent.connect_and_start()
    assert agent.is_connected is True
    assert agent.session.state == ConversationState.LISTENING

    event_types = [e.event_type for e in events]
    assert VoiceEventType.SESSION_STARTED in event_types
    assert VoiceEventType.CONSENT_DISCLOSURE_PLAYED in event_types

    # 2. Simulate User Speech Turn
    await agent.simulate_user_utterance("What are your store hours today?")

    # Allow asyncio loop to process STT stream and ModelManager turn
    await asyncio.sleep(0.15)

    event_types = [e.event_type for e in events]
    assert VoiceEventType.USER_SPEECH_START in event_types
    assert VoiceEventType.TRANSCRIPT_FINAL in event_types
    assert VoiceEventType.AUDIO_OUTPUT_CHUNK in event_types

    # Verify ModelManager executed the OpenRouter call with configured model and key
    assert len(seen_requests) == 1
    assert seen_requests[0]["model"] == "openai/gpt-4o-mini"
    assert seen_requests[0]["auth"] == "Bearer sk-or-test-browser-voice-key"

    # Verify conversation history (history[0] is disclosure greeting, history[1] is user, history[2] is reply)
    assert len(agent.session.history) >= 3
    assert agent.session.history[0]["role"] == "assistant"
    assert "Nexus AI assistant" in agent.session.history[0]["content"]
    assert agent.session.history[1]["role"] == "user"
    assert "store hours" in agent.session.history[1]["content"]
    assert agent.session.history[2]["role"] == "assistant"
    assert "9 AM to 6 PM" in agent.session.history[2]["content"]

    # 3. Disconnect
    await agent.disconnect()
    assert agent.is_connected is False
    assert agent.session.state == ConversationState.TERMINATED
    assert VoiceEventType.SESSION_ENDED in [e.event_type for e in events]


@pytest.mark.asyncio
async def test_livekit_voice_agent_unconfigured_model_manager_fails_closed():
    """Verifies omitting ModelManager emits MODEL_MANAGER_UNCONFIGURED instead of hardcoded scripted replies."""
    events = []
    agent = LiveKitVoiceAgent(
        room_name="test-room-unconfigured",
        participant_identity="caller-alice",
        tenant_id="tenant-demo",
        agent_id="nexus-support",
        stt=MockSTT(),
        tts=MockTTS(),
        disclosure_message="",
        model_manager=None,
        on_event=events.append,
    )
    await agent.connect_and_start()
    await agent.simulate_user_utterance("What are your store hours today?")
    await asyncio.sleep(0.1)

    errors = [e for e in events if e.event_type == VoiceEventType.ERROR]
    assert any(e.payload.get("error_code") == "MODEL_MANAGER_UNCONFIGURED" for e in errors)
    assert [m["role"] for m in agent.session.history] == ["user"]

    await agent.disconnect()


@pytest.mark.asyncio
async def test_barge_in_interruption_handling():
    events = []

    def on_event(event):
        events.append(event)

    stt = MockSTT()
    tts = MockTTS()

    agent = LiveKitVoiceAgent(
        room_name="test-barge-in-room",
        participant_identity="caller-bob",
        tenant_id="tenant-demo",
        agent_id="nexus-support",
        stt=stt,
        tts=tts,
        disclosure_message="",  # No initial greeting to test clean state
        on_event=on_event,
    )

    await agent.connect_and_start()

    # Put agent in SPEAKING state
    speak_task = asyncio.create_task(agent.session.speak("This is a long sentence that the user is about to interrupt right in the middle."))
    await asyncio.sleep(0.04)  # Wait for speech to start
    assert agent.session.state == ConversationState.SPEAKING

    # User interrupts!
    await agent.session.handle_user_speech_start()
    assert agent.session.state == ConversationState.INTERRUPTED

    event_types = [e.event_type for e in events]
    assert VoiceEventType.BARGE_IN_TRIGGERED in event_types
    assert VoiceEventType.BUFFER_CLEARED in event_types

    await speak_task
    await agent.disconnect()


@pytest.mark.asyncio
async def test_max_call_duration_timeout():
    events = []

    def on_event(event):
        events.append(event)

    stt = MockSTT()
    tts = MockTTS()

    agent = LiveKitVoiceAgent(
        room_name="test-timeout-room",
        participant_identity="caller-charlie",
        tenant_id="tenant-demo",
        agent_id="nexus-support",
        stt=stt,
        tts=tts,
        disclosure_message="",
        max_duration_seconds=0.05,  # 50ms cap for test
        on_event=on_event,
    )

    await agent.connect_and_start()
    await asyncio.sleep(0.08)

    # Audio chunk arrives past duration limit
    await agent.session.handle_user_audio_chunk(b"\x00" * 320)

    assert agent.session.state == ConversationState.TERMINATED
    session_ended_event = next(e for e in events if e.event_type == VoiceEventType.SESSION_ENDED)
    assert session_ended_event.payload["reason"] == "CALL_DURATION_EXCEEDED"
