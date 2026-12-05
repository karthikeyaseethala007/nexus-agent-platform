"""
LiveKit Bridge Adapter Connecting `NexusVoiceRuntime` / `AudioStreamingPipeline`
to LiveKit Media Tracks Without Weakening Phase 3B Fencing (Phase 3C.2).

Preserves:
- `MediaEgressGate` (`publication_gate`) as the sole publication fence.
- Distributed `generation_validator` and `fencing_generation` checks.
- Instant `audio_source.clear_queue()` hardware flush on barge-in.
- Clean teardown without creating any competing authorization or identity store.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any, Callable, Optional, Protocol

from src.core.egress_gate import EgressSendResult, MediaEgressGate
from src.speech.audio_converter import AudioConverter
from src.voice_engine.audio_streaming import AudioStreamingPipeline
from src.voice_engine.contracts import AudioEncoding, AudioInputFrame, AudioOutputFrame, VoiceSessionContext
from src.voice_engine.interfaces import SpeechSessionOwnershipError


class LiveKitAudioSourcePort(Protocol):
    """Minimal WebRTC AudioSource interface (native `rtc.AudioSource` or test double)."""

    async def capture_frame(self, frame: Any) -> Any:
        ...

    def clear_queue(self) -> None:
        ...

    async def aclose(self) -> None:
        ...


class _StaleUtteranceFenceError(RuntimeError):
    """Raised inside dispatch critical section when an utterance epoch has been superseded."""


class LiveKitVoiceEngineBridge:
    """
    Additive bridge forwarding LiveKit WebRTC frames into `AudioStreamingPipeline`
    and publishing incremental `AudioOutputFrame`s strictly through `MediaEgressGate`.
    """

    def __init__(
        self,
        *,
        session: VoiceSessionContext,
        pipeline: AudioStreamingPipeline,
        publication_gate: MediaEgressGate,
        audio_source: LiveKitAudioSourcePort,
        frame_builder: Optional[Callable[[bytes, int, int], Any]] = None,
    ) -> None:
        self.session = session
        self.pipeline = pipeline
        self.publication_gate = publication_gate
        self.audio_source = audio_source
        self._frame_builder = frame_builder or AudioConverter.bytes_to_audio_frame
        self._in_seq = 0
        self._closed = False
        self._epoch_lock = threading.RLock()
        self._active_utterance_epoch: int = 0
        self._active_utterance_id: Optional[str] = None
        self._cancelled_utterance_ids: set[str] = set()

    @property
    def current_epoch(self) -> int:
        with self._epoch_lock:
            return self._active_utterance_epoch

    def activate_utterance(self, utterance_id: str) -> int:
        """Atomically advances monotonic utterance epoch and binds the active utterance."""
        with self._epoch_lock:
            self._active_utterance_epoch += 1
            self._active_utterance_id = utterance_id
            self._cancelled_utterance_ids.discard(utterance_id)
            return self._active_utterance_epoch

    def invalidate_utterance(self, utterance_id: Optional[str] = None) -> int:
        """
        Atomically supersedes the active utterance epoch so any suspended or late
        publication from prior generations is rejected before `audio_source.capture_frame`.
        """
        with self._epoch_lock:
            self._active_utterance_epoch += 1
            if self._active_utterance_id is not None:
                self._cancelled_utterance_ids.add(self._active_utterance_id)
                self._active_utterance_id = None
            if utterance_id:
                self._cancelled_utterance_ids.add(utterance_id)
            return self._active_utterance_epoch

    def is_utterance_current(self, utterance_id: str, utterance_epoch: Optional[int] = None) -> bool:
        with self._epoch_lock:
            if self._closed:
                return False
            if utterance_id in self._cancelled_utterance_ids:
                return False
            if utterance_epoch is not None and utterance_epoch != self._active_utterance_epoch:
                return False
            if self._active_utterance_id is not None and utterance_id != self._active_utterance_id:
                return False
            return True

    def ingest_livekit_frame(self, frame: Any, *, frame_duration_ms: int = 20) -> int:
        """
        Normalizes an incoming `rtc.AudioFrame` (or duck-typed test frame) and pushes
        it into `AudioStreamingPipeline` with session + fencing metadata.
        """
        if self._closed or not self.publication_gate.is_open:
            raise SpeechSessionOwnershipError("LiveKit bridge is closed or fenced.")

        pcm_bytes = AudioConverter.audio_frame_to_bytes(frame) if not isinstance(frame, dict) else frame["data"]
        sample_rate = getattr(frame, "sample_rate", None) or frame["sample_rate"]
        num_channels = getattr(frame, "num_channels", None) or frame.get("num_channels", 1)

        in_frame = AudioInputFrame(
            tenant_id=self.session.tenant_id,
            session_id=self.session.session_id,
            correlation_id=self.session.correlation_id,
            sequence=self._in_seq,
            timestamp_ns=time.time_ns(),
            sample_rate=int(sample_rate),
            channels=int(num_channels),
            encoding=AudioEncoding.PCM_S16LE,
            frame_duration_ms=frame_duration_ms,
            data=pcm_bytes,
            fencing_generation=self.session.fencing_generation,
        )
        self._in_seq += 1
        return self.pipeline.push_input(in_frame)

    async def publish_output_frame(
        self,
        out_frame: AudioOutputFrame,
        *,
        utterance_epoch: Optional[int] = None,
    ) -> EgressSendResult:
        """Publishes one outbound PCM16 frame strictly through `MediaEgressGate` and utterance fencing."""
        if self._closed:
            return EgressSendResult(
                admitted=False,
                dispatched=False,
                completed=False,
                rejected_before_dispatch=True,
                completed_after_fence=False,
                reason="BRIDGE_CLOSED",
                fencing_generation=self.session.fencing_generation,
            )
        if out_frame.tenant_id != self.session.tenant_id or out_frame.session_id != self.session.session_id:
            raise SpeechSessionOwnershipError("Outbound frame tenant/session mismatch.")
        if out_frame.fencing_generation != self.session.fencing_generation:
            self.publication_gate.begin_fence(reason="STALE_FENCING_GENERATION")
            raise SpeechSessionOwnershipError("Stale fencing generation rejected at LiveKit bridge.")
        if not self.is_utterance_current(out_frame.utterance_id, utterance_epoch):
            return EgressSendResult(
                admitted=False,
                dispatched=False,
                completed=False,
                rejected_before_dispatch=True,
                completed_after_fence=False,
                reason="STALE_UTTERANCE_EPOCH",
                fencing_generation=self.session.fencing_generation,
            )

        lk_frame = self._frame_builder(out_frame.data, out_frame.sample_rate, out_frame.channels)

        async def _fenced_capture() -> Any:
            if not self.is_utterance_current(out_frame.utterance_id, utterance_epoch):
                raise _StaleUtteranceFenceError("Utterance superseded before capture dispatch.")
            return await self.audio_source.capture_frame(lk_frame)

        result = await self.publication_gate.execute("audio_capture", _fenced_capture)
        if not result.completed and result.reason == "SEND_ERROR:_StaleUtteranceFenceError":
            return EgressSendResult(
                admitted=result.admitted,
                dispatched=False,
                completed=False,
                rejected_before_dispatch=True,
                completed_after_fence=False,
                reason="STALE_UTTERANCE_EPOCH",
                fencing_generation=self.session.fencing_generation,
            )
        if result.rejected_before_dispatch and result.reason != "STALE_UTTERANCE_EPOCH":
            # Ownership validation failed or session gate fenced: flush hardware queue immediately
            self.audio_source.clear_queue()
        return result

    async def trigger_barge_in(self) -> int:
        """Flushes both LiveKit native AudioSource buffer and pipeline queue immediately."""
        self.invalidate_utterance()
        self.audio_source.clear_queue()
        return self.pipeline.flush_on_barge_in()

    async def close(self, *, reason: str = "BRIDGE_TERMINATED", timeout_sec: float = 2.0) -> None:
        if self._closed:
            return
        self._closed = True
        self.publication_gate.begin_fence(reason=reason)
        self.audio_source.clear_queue()
        await self.publication_gate.close_and_drain(reason=reason, timeout_sec=timeout_sec)
        await self.pipeline.close_with_timeout(
            cleanup_coros=(self.audio_source.aclose(),),
            timeout_sec=timeout_sec,
        )
