"""
Provider-Independent Streaming STT/TTS Contracts & Explicit Registry (Phase 3C.1).

Zero silent fallback: requested engine IDs resolve explicitly or fail closed.
"""

from __future__ import annotations

import abc
from typing import AsyncIterator, Dict, Optional

from src.voice_engine.contracts import (
    AudioInputFrame,
    CancellationContext,
    LicenseStatus,
    SpeechEngineCapabilities,
    SpeechEngineHealth,
    SpeechGenerationChunk,
    SpeechGenerationRequest,
    SpeechRecognitionResult,
    VoiceEngineConfig,
    VoiceSessionContext,
)


class SpeechEngineError(Exception):
    """Base fail-closed error for Nexus speech engine operations."""


class SpeechValidationError(SpeechEngineError):
    """Raised when audio framing, encoding, sample rate, or payload validation fails."""


class SpeechUnauthorizedError(SpeechEngineError):
    """Raised on authentication, missing authorization, or cross-tenant access violation."""


class SpeechConsentError(SpeechEngineError):
    """Raised when required speaker consent is missing or revoked."""


class SpeechLicenseBlockedError(SpeechEngineError):
    """Raised when an engine/model lacks required licensing clearance for the active mode."""


class SpeechBackpressureError(SpeechEngineError):
    """Raised when bounded queues or concurrency limits are saturated."""


class SpeechTimeoutError(SpeechEngineError):
    """Raised when an STT/TTS operation exceeds its explicit deadline."""


class SpeechProviderFailureError(SpeechEngineError):
    """Raised when an upstream or local speech engine fails without fallback."""


class SpeechMockProhibitedError(SpeechEngineError):
    """Raised when a mock engine is requested without explicit test authorization."""


class SpeechSessionOwnershipError(SpeechEngineError):
    """Raised when distributed ownership / fencing validation fails for a session."""


class StreamingSTTEngine(abc.ABC):
    """Provider-independent streaming speech-to-text contract."""

    @abc.abstractmethod
    def capabilities(self) -> SpeechEngineCapabilities:
        """Returns explicit immutable engine capabilities."""

    @abc.abstractmethod
    async def health(self) -> SpeechEngineHealth:
        """Returns current health and license readiness snapshot."""

    @abc.abstractmethod
    async def open_stream(
        self,
        session: VoiceSessionContext,
        cancellation: CancellationContext,
    ) -> None:
        """Initializes session-scoped STT stream."""

    @abc.abstractmethod
    async def push_frame(self, frame: AudioInputFrame, cancellation: CancellationContext) -> None:
        """Pushes one validated inbound audio frame (respecting backpressure/cancellation)."""

    @abc.abstractmethod
    async def stream_results(
        self,
        session: VoiceSessionContext,
        cancellation: CancellationContext,
    ) -> AsyncIterator[SpeechRecognitionResult]:
        """Yields incremental partial and final recognition results."""

    @abc.abstractmethod
    async def close_stream(self, session: VoiceSessionContext) -> None:
        """Releases engine resources cleanly for this session."""


class IncrementalTTSSession(abc.ABC):
    """
    Single-connection incremental TTS synthesis session accepting sequential speech
    clauses while streaming PCM16 audio frames concurrently.
    """

    @abc.abstractmethod
    async def send_text(self, text_chunk: str) -> None:
        """Submits the next completed speech clause over the open provider session."""

    @abc.abstractmethod
    async def end_input(self) -> None:
        """Signals end-of-text input (EOS) for this turn without opening a new socket."""

    @abc.abstractmethod
    async def receive_chunks(self) -> AsyncIterator[SpeechGenerationChunk]:
        """Async iterator yielding validated 20ms PCM16 chunks until EOS or cancellation."""

    @abc.abstractmethod
    async def cancel(self, reason: str = "cancelled") -> None:
        """Requests upstream synthesis cancellation and stops outbound audio cleanly."""

    @abc.abstractmethod
    async def close(self) -> None:
        """Releases WebSocket/session resources idempotently."""


class StreamingTTSEngine(abc.ABC):
    """Provider-independent streaming text-to-speech contract."""

    @abc.abstractmethod
    def capabilities(self) -> SpeechEngineCapabilities:
        """Returns explicit immutable engine capabilities."""

    @abc.abstractmethod
    async def health(self) -> SpeechEngineHealth:
        """Returns current health and license readiness snapshot."""

    @abc.abstractmethod
    async def synthesize_stream(
        self,
        request: SpeechGenerationRequest,
        session: VoiceSessionContext,
        cancellation: CancellationContext,
    ) -> AsyncIterator[SpeechGenerationChunk]:
        """Yields validated PCM16 chunks while honoring cancellation and timeouts."""

    @abc.abstractmethod
    async def close(self) -> None:
        """Releases client/engine resources."""


class SpeechEngineRegistry:
    """
    Explicit engine resolver enforcing licensing and mock prohibitions with ZERO silent fallback.
    """

    def __init__(self, config: VoiceEngineConfig) -> None:
        self.config = config
        self._stt_engines: Dict[str, StreamingSTTEngine] = {}
        self._tts_engines: Dict[str, StreamingTTSEngine] = {}

    def register_stt(self, engine: StreamingSTTEngine) -> None:
        caps = engine.capabilities()
        self._validate_registration(caps)
        self._stt_engines[caps.engine_id] = engine

    def register_tts(self, engine: StreamingTTSEngine) -> None:
        caps = engine.capabilities()
        self._validate_registration(caps)
        self._tts_engines[caps.engine_id] = engine

    def _validate_registration(self, caps: SpeechEngineCapabilities) -> None:
        if caps.is_mock and not self.config.allow_explicit_test_mock:
            raise SpeechMockProhibitedError(
                f"Mock speech engine '{caps.engine_id}' rejected: allow_explicit_test_mock=False."
            )
        if self.config.commercial_mode:
            if caps.license_status != LicenseStatus.CLEARED_FOR_COMMERCIAL_REVIEW:
                raise SpeechLicenseBlockedError(
                    f"Engine '{caps.engine_id}' blocked in commercial_mode (status={caps.license_status.value})."
                )
        else:
            if caps.license_status in (LicenseStatus.REJECTED, LicenseStatus.RESTRICTED, LicenseStatus.UNKNOWN):
                # UNKNOWN/RESTRICTED cannot run silently even in R&D unless explicitly R&D-cleared
                if not caps.is_mock:
                    raise SpeechLicenseBlockedError(
                        f"Engine '{caps.engine_id}' license status '{caps.license_status.value}' is not cleared."
                    )

    def get_stt(self, engine_id: str) -> StreamingSTTEngine:
        engine = self._stt_engines.get(engine_id)
        if engine is None:
            raise SpeechProviderFailureError(
                f"Requested STT engine '{engine_id}' is not registered; silent fallback is disabled."
            )
        self._assert_runtime_allowed(engine.capabilities())
        return engine

    def get_tts(self, engine_id: str) -> StreamingTTSEngine:
        engine = self._tts_engines.get(engine_id)
        if engine is None:
            raise SpeechProviderFailureError(
                f"Requested TTS engine '{engine_id}' is not registered; silent fallback is disabled."
            )
        self._assert_runtime_allowed(engine.capabilities())
        return engine

    def _assert_runtime_allowed(self, caps: SpeechEngineCapabilities) -> None:
        if caps.is_mock and not self.config.allow_explicit_test_mock:
            raise SpeechMockProhibitedError(
                f"Mock engine '{caps.engine_id}' is prohibited in configuration '{self.config.environment}'."
            )
        if self.config.commercial_mode and caps.license_status != LicenseStatus.CLEARED_FOR_COMMERCIAL_REVIEW:
            raise SpeechLicenseBlockedError(
                f"Engine '{caps.engine_id}' does not hold commercial clearance."
            )
