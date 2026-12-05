"""Pluggable Speech-to-Text (STT) and Text-to-Speech (TTS) interfaces."""

from __future__ import annotations

import abc
from dataclasses import dataclass
from typing import AsyncIterator, Callable, Optional


@dataclass
class STTResult:
    text: str
    is_final: bool
    confidence: float
    end_of_turn: bool = False
    speech_duration_ms: int = 0


@dataclass
class TTSAudioChunk:
    audio_bytes: bytes
    sample_rate: int
    is_final: bool
    format: str = "pcm_s16le"  # "pcm_s16le", "audio/wav", "audio/x-mulaw"


class BaseSTT(abc.ABC):
    """Abstract interface for streaming Speech-to-Text engines."""

    @abc.abstractmethod
    async def initialize(self) -> None:
        """Connects WebSocket or initializes local speech engine."""
        pass

    @abc.abstractmethod
    async def push_audio(self, chunk: bytes) -> None:
        """Pushes raw PCM audio chunk (e.g. 20ms G.711 or 16kHz PCM)."""
        pass

    @abc.abstractmethod
    async def stream_results(self) -> AsyncIterator[STTResult]:
        """Yields partial and final transcription results."""
        pass

    @abc.abstractmethod
    async def close(self) -> None:
        """Closes connection and flushes remaining audio."""
        pass


class BaseTTS(abc.ABC):
    """Abstract interface for streaming Text-to-Speech engines."""

    @abc.abstractmethod
    async def initialize(self) -> None:
        """Initializes client session."""
        pass

    @abc.abstractmethod
    async def synthesize_stream(self, text: str) -> AsyncIterator[TTSAudioChunk]:
        """Synthesizes text into streaming audio chunks."""
        pass

    @abc.abstractmethod
    async def interrupt(self) -> None:
        """Cancels active speech synthesis on user barge-in."""
        pass

    @abc.abstractmethod
    async def close(self) -> None:
        """Releases client resources."""
        pass
