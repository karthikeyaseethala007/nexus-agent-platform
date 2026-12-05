"""
Typed Audio, Session, Cancellation, Licensing, and Telemetry Contracts (Phase 3C.1).

Internal reference audio format: signed 16-bit little-endian linear PCM (`pcm_s16le`).
Every contract enforces strict sample-rate, channel, payload-size, alignment,
tenant/session scoping, and fail-closed invariants via Pydantic v2.
"""

from __future__ import annotations

import asyncio
import threading
import time
from enum import Enum
from typing import FrozenSet, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, model_validator


ALLOWED_PCM_SAMPLE_RATES: FrozenSet[int] = frozenset({8000, 16000, 24000, 48000})
MAX_INPUT_FRAME_BYTES = 65536
MAX_OUTPUT_FRAME_BYTES = 262144
MAX_TTS_TEXT_CHARS = 4096
MAX_STT_TEXT_CHARS = 16384


class AudioEncoding(str, Enum):
    PCM_S16LE = "pcm_s16le"  # Internal reference format
    MULAW = "audio/x-mulaw"  # Carrier telephony ingress/egress boundary only
    WAV = "audio/wav"        # Offline batch transport only


class SessionLifecycleState(str, Enum):
    INITIALIZING = "initializing"
    ACTIVE = "active"
    INTERRUPTED = "interrupted"
    DRAINING = "draining"
    TERMINATED = "terminated"


class EngineOperation(str, Enum):
    STREAMING_STT = "streaming_stt"
    STREAMING_TTS = "streaming_tts"
    OFFLINE_TTS = "offline_tts"
    OFFLINE_STT = "offline_stt"
    VOICE_DESIGN = "voice_design"
    VOICE_CLONING = "voice_cloning"


class LicenseStatus(str, Enum):
    CLEARED_FOR_INTERNAL_R_AND_D = "CLEARED_FOR_INTERNAL_R_AND_D"
    CLEARED_FOR_COMMERCIAL_REVIEW = "CLEARED_FOR_COMMERCIAL_REVIEW"
    RESTRICTED = "RESTRICTED"
    UNKNOWN = "UNKNOWN"
    REJECTED = "REJECTED"


class TransportMode(str, Enum):
    """Explicit transport provenance for speech engines, metrics, and benchmarks."""

    MOCK = "MOCK"
    INJECTED = "INJECTED"
    LIVE = "LIVE"


def _validate_pcm_payload(
    data: bytes,
    *,
    sample_rate: int,
    channels: int,
    encoding: AudioEncoding,
    frame_duration_ms: int,
    max_bytes: int,
) -> None:
    if len(data) == 0:
        raise ValueError("Audio payload must not be empty.")
    if len(data) > max_bytes:
        raise ValueError(f"Audio payload size {len(data)} exceeds maximum {max_bytes} bytes.")

    if encoding == AudioEncoding.PCM_S16LE:
        if sample_rate not in ALLOWED_PCM_SAMPLE_RATES:
            raise ValueError(
                f"PCM16 sample_rate {sample_rate} must be one of {sorted(ALLOWED_PCM_SAMPLE_RATES)}."
            )
        bytes_per_sample_frame = 2 * channels
        if len(data) % bytes_per_sample_frame != 0:
            raise ValueError(
                f"PCM16 payload length {len(data)} is not aligned to {bytes_per_sample_frame}-byte sample frames."
            )
        expected_samples = (sample_rate * frame_duration_ms) // 1000
        actual_samples = len(data) // bytes_per_sample_frame
        if actual_samples != expected_samples:
            raise ValueError(
                f"PCM16 sample count {actual_samples} does not match frame_duration_ms={frame_duration_ms} "
                f"at {sample_rate}Hz ({expected_samples} samples expected)."
            )
    elif encoding == AudioEncoding.MULAW:
        if sample_rate != 8000 or channels != 1:
            raise ValueError("G.711 mu-law frames must be 8000Hz mono (channels=1).")
        expected_samples = (sample_rate * frame_duration_ms) // 1000
        if len(data) != expected_samples:
            raise ValueError(
                f"mu-law frame length {len(data)} does not match frame_duration_ms={frame_duration_ms} "
                f"({expected_samples} bytes expected)."
            )
    elif encoding == AudioEncoding.WAV:
        if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
            raise ValueError("WAV payload must contain valid RIFF/WAVE header.")


class AudioInputFrame(BaseModel):
    """Typed inbound audio frame normalized toward internal PCM16 reference representation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str = Field(min_length=1, max_length=64)
    session_id: str = Field(min_length=1, max_length=128)
    correlation_id: str = Field(min_length=1, max_length=128)
    sequence: int = Field(ge=0)
    timestamp_ns: int = Field(ge=0)
    sample_rate: int
    channels: int = Field(default=1, ge=1, le=2)
    encoding: AudioEncoding = AudioEncoding.PCM_S16LE
    frame_duration_ms: int = Field(default=20, ge=10, le=200)
    data: bytes
    fencing_generation: Optional[int] = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _validate_audio(self) -> "AudioInputFrame":
        _validate_pcm_payload(
            self.data,
            sample_rate=self.sample_rate,
            channels=self.channels,
            encoding=self.encoding,
            frame_duration_ms=self.frame_duration_ms,
            max_bytes=MAX_INPUT_FRAME_BYTES,
        )
        return self


class AudioOutputFrame(BaseModel):
    """Typed outbound audio frame for LiveKit WebRTC track or carrier edge adapter."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str = Field(min_length=1, max_length=64)
    session_id: str = Field(min_length=1, max_length=128)
    correlation_id: str = Field(min_length=1, max_length=128)
    utterance_id: str = Field(min_length=1, max_length=128)
    sequence: int = Field(ge=0)
    timestamp_ns: int = Field(ge=0)
    sample_rate: int
    channels: int = Field(default=1, ge=1, le=2)
    encoding: AudioEncoding = AudioEncoding.PCM_S16LE
    frame_duration_ms: int = Field(default=20, ge=10, le=500)
    data: bytes
    is_final: bool = False
    ttfa_ms: Optional[float] = Field(default=None, ge=0.0)
    fencing_generation: Optional[int] = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _validate_audio(self) -> "AudioOutputFrame":
        _validate_pcm_payload(
            self.data,
            sample_rate=self.sample_rate,
            channels=self.channels,
            encoding=self.encoding,
            frame_duration_ms=self.frame_duration_ms,
            max_bytes=MAX_OUTPUT_FRAME_BYTES,
        )
        return self


class SpeechRecognitionResult(BaseModel):
    """Normalized partial or final STT recognition event."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str = Field(min_length=1, max_length=64)
    session_id: str = Field(min_length=1, max_length=128)
    correlation_id: str = Field(min_length=1, max_length=128)
    engine_id: str = Field(min_length=1, max_length=64)
    sequence: int = Field(ge=0)
    timestamp_ns: int = Field(ge=0)
    text: str = Field(max_length=MAX_STT_TEXT_CHARS)
    is_final: bool
    end_of_turn: bool = False
    confidence: float = Field(ge=0.0, le=1.0)
    speech_start_ms: int = Field(default=0, ge=0)
    speech_end_ms: int = Field(default=0, ge=0)
    processing_latency_ms: float = Field(default=0.0, ge=0.0)
    error_code: Optional[str] = None
    cancelled: bool = False

    @model_validator(mode="after")
    def _validate_span(self) -> "SpeechRecognitionResult":
        if self.speech_end_ms and self.speech_end_ms < self.speech_start_ms:
            raise ValueError("speech_end_ms must be >= speech_start_ms.")
        return self


class SpeechGenerationRequest(BaseModel):
    """Typed provider-independent TTS request enforcing payload, consent, and fallback policies."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str = Field(min_length=1, max_length=64)
    agent_id: str = Field(min_length=1, max_length=64)
    session_id: str = Field(min_length=1, max_length=128)
    correlation_id: str = Field(min_length=1, max_length=128)
    utterance_id: str = Field(min_length=1, max_length=128)
    text: str = Field(min_length=1, max_length=MAX_TTS_TEXT_CHARS)
    language: str = Field(default="en", min_length=2, max_length=16)
    engine_id: str = Field(min_length=1, max_length=64)
    voice_id: str = Field(min_length=1, max_length=128)
    target_sample_rate: int = Field(default=24000)
    target_channels: int = Field(default=1, ge=1, le=2)
    target_encoding: AudioEncoding = AudioEncoding.PCM_S16LE
    stream: bool = True
    is_cloned_voice: bool = False
    consent_record_id: Optional[str] = None
    timeout_ms: int = Field(default=10000, ge=100, le=120000)
    allow_fallback: bool = False
    fencing_generation: Optional[int] = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _validate_policy(self) -> "SpeechGenerationRequest":
        if self.target_encoding != AudioEncoding.PCM_S16LE:
            raise ValueError("Internal generation contract requires PCM_S16LE encoding.")
        if self.target_sample_rate not in ALLOWED_PCM_SAMPLE_RATES:
            raise ValueError(
                f"target_sample_rate {self.target_sample_rate} must be one of {sorted(ALLOWED_PCM_SAMPLE_RATES)}."
            )
        if self.allow_fallback:
            raise ValueError("Silent or implicit provider fallback is prohibited (allow_fallback must be False).")
        if self.is_cloned_voice and not (self.consent_record_id or "").strip():
            raise ValueError("Cloned voice synthesis requires an explicit consent_record_id.")
        return self


class SpeechGenerationChunk(BaseModel):
    """Incremental or terminal audio chunk returned by a streaming TTS engine."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str = Field(min_length=1, max_length=64)
    session_id: str = Field(min_length=1, max_length=128)
    correlation_id: str = Field(min_length=1, max_length=128)
    utterance_id: str = Field(min_length=1, max_length=128)
    engine_id: str = Field(min_length=1, max_length=64)
    sequence: int = Field(ge=0)
    timestamp_ns: int = Field(ge=0)
    audio_bytes: bytes
    sample_rate: int
    channels: int = Field(default=1, ge=1, le=2)
    encoding: AudioEncoding = AudioEncoding.PCM_S16LE
    frame_duration_ms: int = Field(default=20, ge=10, le=500)
    is_final: bool = False
    ttfa_ms: Optional[float] = Field(default=None, ge=0.0)
    processing_time_ms: Optional[float] = Field(default=None, ge=0.0)
    rtf: Optional[float] = Field(default=None, ge=0.0)
    cancelled: bool = False
    error_code: Optional[str] = None

    @model_validator(mode="after")
    def _validate_chunk(self) -> "SpeechGenerationChunk":
        if not self.cancelled and not self.error_code:
            _validate_pcm_payload(
                self.audio_bytes,
                sample_rate=self.sample_rate,
                channels=self.channels,
                encoding=self.encoding,
                frame_duration_ms=self.frame_duration_ms,
                max_bytes=MAX_OUTPUT_FRAME_BYTES,
            )
        elif len(self.audio_bytes) > MAX_OUTPUT_FRAME_BYTES:
            raise ValueError("Cancelled/error chunk payload exceeds MAX_OUTPUT_FRAME_BYTES.")
        return self


class VoiceSessionContext(BaseModel):
    """Immutable session identity & distributed fencing descriptor (not authoritative without DB lease check)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str = Field(min_length=1, max_length=64)
    agent_id: str = Field(min_length=1, max_length=64)
    session_id: str = Field(min_length=1, max_length=128)
    correlation_id: str = Field(min_length=1, max_length=128)
    principal_id: str = Field(min_length=1, max_length=128)
    fencing_generation: int = Field(ge=1)
    ownership_authority: str = Field(default="postgres_lease_fenced", min_length=1, max_length=64)
    lifecycle_state: SessionLifecycleState = SessionLifecycleState.INITIALIZING
    sample_rate: int = Field(default=16000)
    channels: int = Field(default=1, ge=1, le=2)
    max_input_queue_frames: int = Field(default=64, ge=4, le=2048)
    max_output_queue_frames: int = Field(default=64, ge=4, le=2048)
    recording_consent_id: Optional[str] = None
    created_at_ns: int = Field(default_factory=time.time_ns, ge=0)

    @model_validator(mode="after")
    def _validate_context(self) -> "VoiceSessionContext":
        if self.sample_rate not in ALLOWED_PCM_SAMPLE_RATES:
            raise ValueError(f"Unsupported session sample_rate={self.sample_rate}.")
        if self.ownership_authority == "process_local_only":
            raise ValueError("Process-local state must not be declared as distributed session authority.")
        return self


class SpeechEngineCapabilities(BaseModel):
    """Explicit static engine capabilities — prevents false assumptions about streaming or sample rates."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    engine_id: str = Field(min_length=1, max_length=64)
    provider_name: str = Field(min_length=1, max_length=64)
    is_mock: bool = False
    supported_operations: Tuple[EngineOperation, ...]
    native_sample_rate: int
    supported_sample_rates: Tuple[int, ...]
    supported_channels: Tuple[int, ...] = (1,)
    supported_encodings: Tuple[AudioEncoding, ...] = (AudioEncoding.PCM_S16LE,)
    supports_true_token_streaming: bool = False
    supports_mid_stream_cancel: bool = False
    max_concurrent_streams: int = Field(default=1, ge=1, le=256)
    license_status: LicenseStatus = LicenseStatus.UNKNOWN

    @model_validator(mode="after")
    def _validate_caps(self) -> "SpeechEngineCapabilities":
        if self.native_sample_rate not in self.supported_sample_rates:
            raise ValueError("native_sample_rate must appear in supported_sample_rates.")
        return self


class SpeechEngineHealth(BaseModel):
    """Point-in-time engine readiness, saturation, and license-gate snapshot."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    engine_id: str = Field(min_length=1, max_length=64)
    healthy: bool
    degraded: bool = False
    active_streams: int = Field(default=0, ge=0)
    max_concurrent_streams: int = Field(default=1, ge=1)
    queue_depth: int = Field(default=0, ge=0)
    last_ttfa_ms: Optional[float] = Field(default=None, ge=0.0)
    last_error_code: Optional[str] = None
    license_cleared_for_env: bool = False
    checked_at_ns: int = Field(default_factory=time.time_ns, ge=0)


class CancellationContext:
    """Thread-safe and asyncio-safe cooperative cancellation token with parent->child propagation."""

    def __init__(
        self,
        *,
        correlation_id: str,
        parent: Optional["CancellationContext"] = None,
    ) -> None:
        self.correlation_id = correlation_id
        self._lock = threading.Lock()
        self._event = asyncio.Event()
        self._cancelled = False
        self._reason: Optional[str] = None
        self._requested_by: Optional[str] = None
        self._requested_at_ns: Optional[int] = None
        self._completed_at_ns: Optional[int] = None
        self._children: list[CancellationContext] = []

        if parent is not None:
            parent._register_child(self)

    def _register_child(self, child: "CancellationContext") -> None:
        already_cancelled = False
        reason: Optional[str] = None
        requested_by: Optional[str] = None
        with self._lock:
            self._children.append(child)
            already_cancelled = self._cancelled
            reason = self._reason
            requested_by = self._requested_by
        if already_cancelled:
            child.cancel(reason=reason or "PARENT_CANCELLED", requested_by=requested_by or "parent")

    @property
    def is_cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    @property
    def reason(self) -> Optional[str]:
        with self._lock:
            return self._reason

    @property
    def requested_at_ns(self) -> Optional[int]:
        with self._lock:
            return self._requested_at_ns

    @property
    def completed_at_ns(self) -> Optional[int]:
        with self._lock:
            return self._completed_at_ns

    def cancel(self, reason: str = "BARGE_IN", requested_by: str = "runtime") -> None:
        children: list[CancellationContext] = []
        with self._lock:
            if not self._cancelled:
                self._cancelled = True
                self._reason = reason
                self._requested_by = requested_by
                self._requested_at_ns = time.monotonic_ns()
                self._event.set()
            children = list(self._children)
        for child in children:
            child.cancel(reason=reason, requested_by=requested_by)

    def mark_completed(self) -> None:
        with self._lock:
            if self._completed_at_ns is None:
                self._completed_at_ns = time.monotonic_ns()

    def cancellation_latency_ms(self) -> Optional[float]:
        with self._lock:
            if self._requested_at_ns is None or self._completed_at_ns is None:
                return None
            return max(0.0, (self._completed_at_ns - self._requested_at_ns) / 1_000_000.0)

    async def wait_cancelled(self) -> None:
        await self._event.wait()


class SpeechUsageMetrics(BaseModel):
    """Structured per-turn/per-operation telemetry payload (zero raw audio or unredacted PII)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: str = Field(min_length=1, max_length=64)
    agent_id: str = Field(min_length=1, max_length=64)
    session_id: str = Field(min_length=1, max_length=128)
    correlation_id: str = Field(min_length=1, max_length=128)
    operation: EngineOperation
    engine_id: str = Field(min_length=1, max_length=64)
    model_id: str = Field(min_length=1, max_length=128)
    is_mock: bool = False
    transport_mode: TransportMode = TransportMode.MOCK
    ttfa_ms: Optional[float] = Field(default=None, ge=0.0)
    stt_latency_ms: Optional[float] = Field(default=None, ge=0.0)
    llm_ttft_ms: Optional[float] = Field(default=None, ge=0.0)
    tts_latency_ms: Optional[float] = Field(default=None, ge=0.0)
    end_to_end_turn_ms: Optional[float] = Field(default=None, ge=0.0)
    rtf: Optional[float] = Field(default=None, ge=0.0)
    cancellation_latency_ms: Optional[float] = Field(default=None, ge=0.0)
    queue_depth: int = Field(default=0, ge=0)
    memory_mb: Optional[float] = Field(default=None, ge=0.0)
    gpu_memory_mb: Optional[float] = Field(default=None, ge=0.0)
    redacted_transcript_hash: Optional[str] = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def _validate_transport_consistency(self) -> "SpeechUsageMetrics":
        if self.is_mock and self.transport_mode != TransportMode.MOCK:
            raise ValueError("Mock engine usage metrics must declare transport_mode=TransportMode.MOCK.")
        return self


class VoiceConsentRecord(BaseModel):
    """Explicit speaker consent metadata required prior to recording retention or voice cloning."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    consent_record_id: str = Field(min_length=1, max_length=128)
    tenant_id: str = Field(min_length=1, max_length=64)
    voice_id: str = Field(min_length=1, max_length=128)
    speaker_attestation_hash: str = Field(min_length=16, max_length=128)
    granted_by_principal_id: str = Field(min_length=1, max_length=128)
    scope: str = Field(default="internal_r_and_d", min_length=1, max_length=64)
    outbound_telephony_approved: bool = False
    revoked: bool = False
    granted_at_ns: int = Field(default_factory=time.time_ns, ge=0)
    revoked_at_ns: Optional[int] = Field(default=None, ge=0)


class VoiceEngineConfig(BaseModel):
    """Schema-validated runtime settings for the Phase 3C.1 voice engine foundation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    environment: str = Field(default="internal_rd", pattern="^(internal_rd|test|development|staging|production)$")
    commercial_mode: bool = False
    allow_explicit_test_mock: bool = False
    voicestudio_adapter_enabled: bool = False
    max_concurrent_sessions_global: int = Field(default=4, ge=1, le=512)
    max_concurrent_sessions_per_tenant: int = Field(default=2, ge=1, le=128)
    max_input_queue_frames: int = Field(default=64, ge=4, le=2048)
    max_output_queue_frames: int = Field(default=64, ge=4, le=2048)
    stt_timeout_ms: int = Field(default=8000, ge=100, le=60000)
    tts_timeout_ms: int = Field(default=10000, ge=100, le=120000)
    barge_in_target_ms: int = Field(default=250, ge=50, le=2000)
    retention_ttl_seconds: int = Field(default=0, ge=0, le=86400)

    @model_validator(mode="after")
    def _validate_env_safety(self) -> "VoiceEngineConfig":
        if self.commercial_mode or self.environment in ("staging", "production"):
            if self.allow_explicit_test_mock:
                raise ValueError("Mock engines cannot be allowed in commercial/staging/production configuration.")
        if self.max_concurrent_sessions_per_tenant > self.max_concurrent_sessions_global:
            raise ValueError("max_concurrent_sessions_per_tenant cannot exceed max_concurrent_sessions_global.")
        return self
