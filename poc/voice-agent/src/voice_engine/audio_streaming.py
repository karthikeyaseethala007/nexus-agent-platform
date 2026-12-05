"""
Bounded Real-Time Audio Streaming Pipeline (Phase 3C.2).

Enforces:
- PCM16 internal reference format (`AudioEncoding.PCM_S16LE`).
- Documented conversion via Nexus `MuLawCodec` and `BandLimitedAudioResampler`
  (never opaque third-party codec forks).
- Strictly bounded input & output queues (`SpeechBackpressureError` on saturation).
- Monotonic sequence enforcement & stale fencing-generation rejection.
- Utterance epoch isolation + instant barge-in queue flush (preventing stale utterance chunks).
- Bounded timeout shutdown on hung providers.
"""

from __future__ import annotations

import asyncio
import time
from typing import Callable, List, Optional

from src.telephony.codecs import BandLimitedAudioResampler, MuLawCodec
from src.voice_engine.contracts import (
    AudioEncoding,
    AudioInputFrame,
    AudioOutputFrame,
    CancellationContext,
    SpeechGenerationChunk,
)
from src.voice_engine.interfaces import (
    SpeechBackpressureError,
    SpeechSessionOwnershipError,
    SpeechTimeoutError,
    SpeechValidationError,
)


OwnershipCheck = Callable[[str, int], bool]


class AudioStreamingPipeline:
    """Per-session bounded PCM16 audio pipeline with fencing, resampling, and barge-in isolation."""

    def __init__(
        self,
        *,
        tenant_id: str,
        session_id: str,
        correlation_id: str,
        fencing_generation: int,
        internal_sample_rate: int = 16000,
        max_input_queue_frames: int = 32,
        max_output_queue_frames: int = 32,
        ownership_validator: Optional[OwnershipCheck] = None,
    ) -> None:
        self.tenant_id = tenant_id
        self.session_id = session_id
        self.correlation_id = correlation_id
        self.fencing_generation = fencing_generation
        self.internal_sample_rate = internal_sample_rate
        self._ownership_validator = ownership_validator

        self.root_cancellation = CancellationContext(correlation_id=correlation_id)
        self.input_queue: asyncio.Queue[AudioInputFrame] = asyncio.Queue(maxsize=max_input_queue_frames)
        self.output_queue: asyncio.Queue[AudioOutputFrame] = asyncio.Queue(maxsize=max_output_queue_frames)

        self._last_in_seq: int = -1
        self._active_utterance_id: Optional[str] = None
        self._cancelled_utterance_ids: set[str] = set()
        self._closed: bool = False
        self.flushed_barge_in_frames: int = 0

    def _assert_active_ownership(self, frame_generation: Optional[int] = None) -> None:
        if self._closed or self.root_cancellation.is_cancelled:
            raise SpeechSessionOwnershipError("Audio pipeline is closed or cancelled.")
        if frame_generation is not None and frame_generation != self.fencing_generation:
            raise SpeechSessionOwnershipError(
                f"Stale fencing_generation={frame_generation} (expected {self.fencing_generation})."
            )
        if self._ownership_validator is not None:
            try:
                ok = bool(self._ownership_validator(self.session_id, self.fencing_generation))
            except Exception as exc:
                raise SpeechSessionOwnershipError(f"Ownership validator error: {type(exc).__name__}") from exc
            if not ok:
                raise SpeechSessionOwnershipError(
                    f"Session '{self.session_id}' lost distributed ownership for generation {self.fencing_generation}."
                )

    def normalize_input_frame(self, frame: AudioInputFrame) -> AudioInputFrame:
        """Validates ownership/sequence and normalizes rate/encoding into internal PCM16."""
        if frame.tenant_id != self.tenant_id or frame.session_id != self.session_id:
            raise SpeechSessionOwnershipError("Frame tenant/session identity mismatch.")
        self._assert_active_ownership(frame.fencing_generation)
        if frame.sequence <= self._last_in_seq:
            raise SpeechValidationError(
                f"Duplicate or out-of-order input sequence {frame.sequence} <= {self._last_in_seq}."
            )

        pcm_data = frame.data
        rate = frame.sample_rate
        if frame.encoding == AudioEncoding.MULAW:
            pcm_data = MuLawCodec.mulaw_to_pcm16(pcm_data)
            rate = 8000
        elif frame.encoding != AudioEncoding.PCM_S16LE:
            raise SpeechValidationError(f"Unsupported inbound streaming encoding '{frame.encoding.value}'.")

        if rate != self.internal_sample_rate:
            pcm_data = BandLimitedAudioResampler.resample_pcm16(pcm_data, rate, self.internal_sample_rate)

        self._last_in_seq = frame.sequence
        return AudioInputFrame(
            tenant_id=frame.tenant_id,
            session_id=frame.session_id,
            correlation_id=frame.correlation_id,
            sequence=frame.sequence,
            timestamp_ns=frame.timestamp_ns,
            sample_rate=self.internal_sample_rate,
            channels=frame.channels,
            encoding=AudioEncoding.PCM_S16LE,
            frame_duration_ms=frame.frame_duration_ms,
            data=pcm_data,
            fencing_generation=self.fencing_generation,
        )

    def push_input(self, frame: AudioInputFrame) -> int:
        normalized = self.normalize_input_frame(frame)
        try:
            self.input_queue.put_nowait(normalized)
        except asyncio.QueueFull as exc:
            raise SpeechBackpressureError(
                f"Inbound audio queue saturated ({self.input_queue.maxsize})."
            ) from exc
        return self.input_queue.qsize()

    def begin_utterance(self, utterance_id: str) -> None:
        self._assert_active_ownership()
        self._cancelled_utterance_ids.discard(utterance_id)
        self._active_utterance_id = utterance_id

    def push_tts_chunk(self, chunk: SpeechGenerationChunk, *, output_sample_rate: Optional[int] = None) -> bool:
        """
        Enqueues one incremental TTS chunk into the outbound queue.
        Returns False (drops safely) if chunk belongs to a cancelled/pre-barge-in utterance.
        """
        self._assert_active_ownership()
        if chunk.tenant_id != self.tenant_id or chunk.session_id != self.session_id:
            raise SpeechSessionOwnershipError("TTS chunk tenant/session mismatch.")
        if chunk.cancelled or chunk.utterance_id in self._cancelled_utterance_ids:
            return False
        if self._active_utterance_id is not None and chunk.utterance_id != self._active_utterance_id:
            return False

        target_rate = output_sample_rate or chunk.sample_rate
        pcm_data = chunk.audio_bytes
        if pcm_data and chunk.sample_rate != target_rate:
            pcm_data = BandLimitedAudioResampler.resample_pcm16(pcm_data, chunk.sample_rate, target_rate)

        out_frame = AudioOutputFrame(
            tenant_id=chunk.tenant_id,
            session_id=chunk.session_id,
            correlation_id=chunk.correlation_id,
            utterance_id=chunk.utterance_id,
            sequence=chunk.sequence,
            timestamp_ns=chunk.timestamp_ns,
            sample_rate=target_rate,
            channels=chunk.channels,
            encoding=AudioEncoding.PCM_S16LE,
            frame_duration_ms=chunk.frame_duration_ms,
            data=pcm_data,
            is_final=chunk.is_final,
            ttfa_ms=chunk.ttfa_ms,
            fencing_generation=self.fencing_generation,
        )
        try:
            self.output_queue.put_nowait(out_frame)
        except asyncio.QueueFull as exc:
            raise SpeechBackpressureError(
                f"Outbound audio queue saturated ({self.output_queue.maxsize})."
            ) from exc
        return True

    def flush_on_barge_in(self) -> int:
        """Fences the active utterance and drains all pending outbound frames immediately."""
        if self._active_utterance_id:
            self._cancelled_utterance_ids.add(self._active_utterance_id)
            self._active_utterance_id = None
        flushed = 0
        while not self.output_queue.empty():
            self.output_queue.get_nowait()
            flushed += 1
        self.flushed_barge_in_frames += flushed
        return flushed

    def drain_output_frames(self) -> List[AudioOutputFrame]:
        frames: List[AudioOutputFrame] = []
        while not self.output_queue.empty():
            frames.append(self.output_queue.get_nowait())
        return frames

    async def close_with_timeout(
        self,
        *,
        cleanup_coros: tuple = (),
        timeout_sec: float = 2.0,
    ) -> None:
        self._closed = True
        self.root_cancellation.cancel(reason="PIPELINE_CLOSED", requested_by="audio_pipeline")
        self.flush_on_barge_in()
        while not self.input_queue.empty():
            self.input_queue.get_nowait()
        for coro in cleanup_coros:
            try:
                await asyncio.wait_for(coro, timeout=timeout_sec)
            except asyncio.TimeoutError as exc:
                raise SpeechTimeoutError("Provider stream cleanup timed out during shutdown.") from exc
