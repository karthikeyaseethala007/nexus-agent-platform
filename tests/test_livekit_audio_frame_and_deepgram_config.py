"""
Regression tests for LiveKit AudioFrameEvent unwrapping, malformed frame safety,
cancellation/termination preservation, and Deepgram duration safeguard propagation.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
import pytest
from livekit import rtc

from src.core.config_schema import ConfigurationError, load_and_validate_runtime_config
from src.core.livekit_agent import LiveKitVoiceAgent
from src.speech.deepgram_stt import DeepgramSTT
from src.speech.factory import build_speech_engines
from src.speech.mock_speech import MockSTT, MockTTS


class _RecordingSTT(MockSTT):
    def __init__(self):
        super().__init__()
        self.received_chunks: list[bytes] = []

    async def push_audio(self, chunk: bytes) -> None:
        self.received_chunks.append(chunk)
        await super().push_audio(chunk)


class _FakeAudioSource:
    """Fake transport so session.start() disclosure has an egress path (D.6.3 C-001)."""

    def __init__(self) -> None:
        self.frames: list = []

    async def capture_frame(self, frame) -> None:
        self.frames.append(frame)

    def clear_queue(self) -> None:
        return None


def _make_agent(stt: MockSTT) -> LiveKitVoiceAgent:
    agent = LiveKitVoiceAgent(
        room_name="room-af-1",
        participant_identity="agent-af-1",
        tenant_id="tenant-af",
        agent_id="agent-af",
        stt=stt,
        tts=MockTTS(),
    )
    agent.audio_source = _FakeAudioSource()
    agent.is_connected = True
    agent.session.is_active = True
    return agent


@pytest.mark.asyncio
async def test_01_02_03_04_05_06_audio_frame_event_unwrapping_validation_and_cancellation():
    """
    1. AudioFrameEvent wrapping a valid rtc.AudioFrame (48kHz) is unwrapped & resampled.
    2. Raw rtc.AudioFrame (16kHz) is accepted directly.
    3. Missing / malformed frames are ignored safely without crashing.
    4. Attributes (sample_rate, num_channels, data) are read from underlying frame.
    5. Malformed frames in stream do not break subsequent valid frames or bypass is_connected guard.
    6. Cancellation and disconnect remain intact.
    """
    stt = _RecordingSTT()
    agent = _make_agent(stt)
    await agent.session.start()
    pushed_vad_rates: list[int] = []
    agent.vad_stream = SimpleNamespace(push_frame=lambda f: pushed_vad_rates.append(f.sample_rate))

    # 1. Valid AudioFrameEvent (48kHz -> resampled to 16kHz for VAD, bytes forwarded to session STT)
    pcm_48k = b"\x01\x00" * 480  # 10ms at 48kHz mono
    raw_48k = rtc.AudioFrame(data=pcm_48k, sample_rate=48000, num_channels=1, samples_per_channel=480)
    ev_48k = rtc.AudioFrameEvent(frame=raw_48k)
    assert not hasattr(ev_48k, "sample_rate")
    await agent.push_audio_frame(ev_48k)
    assert len(pushed_vad_rates) >= 1 and all(r == 16000 for r in pushed_vad_rates)
    assert len(stt.received_chunks) == 1

    # 2. Raw AudioFrame (16kHz)
    before_count = len(pushed_vad_rates)
    pcm_16k = b"\x02\x00" * 160
    raw_16k = rtc.AudioFrame(data=pcm_16k, sample_rate=16000, num_channels=1, samples_per_channel=160)
    await agent.push_audio_frame(raw_16k)
    assert pushed_vad_rates[before_count:] == [16000]
    assert len(stt.received_chunks) == 2

    # 3 & 5. Missing or malformed frames via _consume_remote_audio_stream do not crash worker
    class _MixedStream:
        def __init__(self, items):
            self._items = items

        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            for it in self._items:
                yield it

    malformed_items = [
        None,
        SimpleNamespace(frame=None),
        SimpleNamespace(frame=SimpleNamespace(sample_rate=0, num_channels=1, data=b"\x00\x00")),
        SimpleNamespace(frame=SimpleNamespace(sample_rate=16000, num_channels=-1, data=b"\x00\x00")),
        SimpleNamespace(frame=SimpleNamespace(sample_rate=16000, num_channels=1, data=None)),
        rtc.AudioFrameEvent(frame=raw_16k),
    ]
    await agent._consume_remote_audio_stream(_MixedStream(malformed_items))
    assert len(stt.received_chunks) == 3

    # Disconnected guard still drops frames
    agent.is_connected = False
    await agent.push_audio_frame(ev_48k)
    assert len(stt.received_chunks) == 3

    # 6. Cancellation in _consume_remote_audio_stream exits cleanly, and disconnect completes
    agent.is_connected = True

    class _InfiniteStream:
        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            while True:
                await asyncio.sleep(5.0)
                yield ev_48k

    task = asyncio.create_task(agent._consume_remote_audio_stream(_InfiniteStream()))
    await asyncio.sleep(0.02)
    task.cancel()
    await task
    await agent.disconnect(reason="TEST_END")
    assert agent.is_connected is False


def test_deepgram_duration_safeguards_validation_and_propagation(monkeypatch):
    """
    Part 3: NEXUS_DEEPGRAM_MAX_AUDIO_DURATION_SEC=15 and NEXUS_DEEPGRAM_MAX_SESSION_DURATION_SEC=60
    propagate into DeepgramSTT, fail closed for canary if missing or invalid, and preserve 300s default elsewhere.
    """
    monkeypatch.setenv("NEXUS_ENV", "development")
    monkeypatch.setenv("NEXUS_STT_PROVIDER", "deepgram")
    monkeypatch.setenv("NEXUS_TTS_PROVIDER", "mock")
    monkeypatch.setenv("DEEPGRAM_API_KEY", "dg-test-placeholder-not-real")
    monkeypatch.setenv("NEXUS_TENANT_ID", "tenant-live-canary-01")
    monkeypatch.delenv("NEXUS_DEEPGRAM_MAX_AUDIO_DURATION_SEC", raising=False)
    monkeypatch.delenv("NEXUS_DEEPGRAM_MAX_SESSION_DURATION_SEC", raising=False)

    # Canary fails closed without explicit limits (no silent 300s fallback)
    with pytest.raises(ConfigurationError, match="must be explicitly configured"):
        load_and_validate_runtime_config(role="worker")

    # Invalid values fail closed
    monkeypatch.setenv("NEXUS_DEEPGRAM_MAX_AUDIO_DURATION_SEC", "0")
    monkeypatch.setenv("NEXUS_DEEPGRAM_MAX_SESSION_DURATION_SEC", "60")
    with pytest.raises(ConfigurationError, match="> 0"):
        load_and_validate_runtime_config(role="worker")

    monkeypatch.setenv("NEXUS_DEEPGRAM_MAX_AUDIO_DURATION_SEC", "nan")
    with pytest.raises(ConfigurationError, match="> 0"):
        load_and_validate_runtime_config(role="worker")

    # Valid canary limits propagate to DeepgramSTT
    monkeypatch.setenv("NEXUS_DEEPGRAM_MAX_AUDIO_DURATION_SEC", "15")
    monkeypatch.setenv("NEXUS_DEEPGRAM_MAX_SESSION_DURATION_SEC", "60")
    cfg = load_and_validate_runtime_config(role="worker")
    assert cfg.deepgram_max_audio_duration_sec == 15.0
    assert cfg.deepgram_max_session_duration_sec == 60.0

    stt, _ = build_speech_engines(cfg)
    assert isinstance(stt, DeepgramSTT)
    assert stt.max_audio_duration_sec == 15.0
    assert stt.max_session_duration_sec == 60.0

    # Other environments preserve 300.0s default
    monkeypatch.setenv("NEXUS_TENANT_ID", "tenant-other")
    monkeypatch.delenv("NEXUS_DEEPGRAM_MAX_AUDIO_DURATION_SEC", raising=False)
    monkeypatch.delenv("NEXUS_DEEPGRAM_MAX_SESSION_DURATION_SEC", raising=False)
    cfg_other = load_and_validate_runtime_config(role="worker")
    assert cfg_other.deepgram_max_audio_duration_sec == 300.0
    assert cfg_other.deepgram_max_session_duration_sec == 300.0
