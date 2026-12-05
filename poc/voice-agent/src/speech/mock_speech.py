"""Deterministic Mock STT and TTS engines for isolated testing without cloud API keys."""

from __future__ import annotations

import asyncio
from typing import AsyncIterator, List, Optional

from src.speech.base import BaseSTT, BaseTTS, STTResult, TTSAudioChunk


class MockSTT(BaseSTT):
    """Simulates real-time streaming speech recognition with turn-taking and endpointing."""

    def __init__(self, sample_rate: int = 16000):
        self.sample_rate = sample_rate
        self.is_connected = False
        self._queue: asyncio.Queue[STTResult] = asyncio.Queue()
        self._received_audio_bytes = 0

    async def initialize(self) -> None:
        self.is_connected = True

    async def push_audio(self, chunk: bytes) -> None:
        self._received_audio_bytes += len(chunk)

    def inject_transcript(self, text: str, is_final: bool = True, end_of_turn: bool = True) -> None:
        """Injects a simulated speech recognition result (used by test harness & browser demo)."""
        result = STTResult(
            text=text,
            is_final=is_final,
            confidence=0.98,
            end_of_turn=end_of_turn,
            speech_duration_ms=len(text) * 40,
        )
        self._queue.put_nowait(result)

    async def stream_results(self) -> AsyncIterator[STTResult]:
        while self.is_connected or not self._queue.empty():
            try:
                result = await asyncio.wait_for(self._queue.get(), timeout=0.1)
                yield result
                self._queue.task_done()
            except asyncio.TimeoutError:
                if not self.is_connected:
                    break
                await asyncio.sleep(0.01)

    async def close(self) -> None:
        self.is_connected = False


class MockTTS(BaseTTS):
    """Simulates real-time streaming speech synthesis with low-latency chunk emission and barge-in."""

    def __init__(self, sample_rate: int = 24000):
        self.sample_rate = sample_rate
        self.is_connected = False
        self._interrupted = False

    async def initialize(self) -> None:
        self.is_connected = True
        self._interrupted = False

    async def synthesize_stream(self, text: str) -> AsyncIterator[TTSAudioChunk]:
        self._interrupted = False
        words = text.split()
        total_words = len(words)

        for i, word in enumerate(words):
            if self._interrupted:
                break

            # Simulate 16-bit PCM mono audio chunk (e.g. 50ms per word)
            dummy_pcm = b"\x00\x7f" * (self.sample_rate // 20)
            is_final = (i == total_words - 1)
            
            yield TTSAudioChunk(
                audio_bytes=dummy_pcm,
                sample_rate=self.sample_rate,
                is_final=is_final,
                format="pcm_s16le",
            )
            # Short yield delay to simulate streaming
            await asyncio.sleep(0.02)

    async def interrupt(self) -> None:
        """Instantly terminates audio synthesis stream on user barge-in."""
        self._interrupted = True

    async def close(self) -> None:
        self.is_connected = False
        self._interrupted = True
