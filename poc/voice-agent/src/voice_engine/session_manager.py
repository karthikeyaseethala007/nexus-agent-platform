"""
Session Manager, Voice Consent Registry, and Nexus Voice Runtime (Phase 3C.1).

Responsibilities:
- Enforces distributed ownership via external fencing/lease validator (fails closed).
- Prevents cross-tenant and cross-session audio or transcript leakage.
- Bounds per-session input/output buffers and global/per-tenant concurrency.
- Coordinates STT -> Turn Endpointing -> LLM callback -> Streaming TTS with
  cooperative cancellation (barge-in) and strict timeouts.
- Never silently substitutes mock or fallback speech providers.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from src.voice_engine.contracts import (
    AudioInputFrame,
    AudioOutputFrame,
    CancellationContext,
    EngineOperation,
    SessionLifecycleState,
    SpeechEngineCapabilities,
    SpeechGenerationRequest,
    SpeechRecognitionResult,
    SpeechUsageMetrics,
    TransportMode,
    VoiceConsentRecord,
    VoiceEngineConfig,
    VoiceSessionContext,
)
from src.voice_engine.interfaces import (
    SpeechBackpressureError,
    SpeechConsentError,
    SpeechEngineRegistry,
    SpeechProviderFailureError,
    SpeechSessionOwnershipError,
    SpeechTimeoutError,
    SpeechUnauthorizedError,
    StreamingSTTEngine,
    StreamingTTSEngine,
)
from src.voice_engine.observability import (
    VoiceObservabilityCollector,
    redact_transcript_for_telemetry,
)
from src.voice_engine.provider_adapters import (
    aggregate_transport_mode,
    resolve_engine_transport_mode,
)


OwnershipValidator = Callable[[str, int], bool]
LLMTurnCallback = Callable[[VoiceSessionContext, str, CancellationContext], Awaitable[str]]


class VoiceConsentRegistry:
    """Tenant-scoped registry for recording & voice-cloning speaker consent and instant revocation."""

    def __init__(self) -> None:
        # Keyed strictly by (tenant_id, consent_record_id)
        self._records: Dict[Tuple[str, str], VoiceConsentRecord] = {}

    def register_consent(self, record: VoiceConsentRecord) -> None:
        self._records[(record.tenant_id, record.consent_record_id)] = record

    def revoke_consent(self, *, tenant_id: str, consent_record_id: str) -> VoiceConsentRecord:
        key = (tenant_id, consent_record_id)
        existing = self._records.get(key)
        if existing is None:
            raise SpeechConsentError(
                f"Consent record '{consent_record_id}' not found for tenant '{tenant_id}'."
            )
        revoked_rec = existing.model_copy(update={"revoked": True, "revoked_at_ns": time.time_ns()})
        self._records[key] = revoked_rec
        return revoked_rec

    def assert_valid(
        self,
        *,
        tenant_id: str,
        consent_record_id: Optional[str],
        voice_id: Optional[str] = None,
        require_outbound_telephony: bool = False,
    ) -> VoiceConsentRecord:
        if not consent_record_id:
            raise SpeechConsentError("Explicit consent_record_id is required; failing closed.")
        record = self._records.get((tenant_id, consent_record_id))
        if record is None:
            raise SpeechConsentError(
                f"Consent record '{consent_record_id}' is missing or belongs to another tenant."
            )
        if record.revoked:
            raise SpeechConsentError(
                f"Consent record '{consent_record_id}' has been revoked."
            )
        if voice_id is not None and record.voice_id != voice_id:
            raise SpeechConsentError(
                f"Consent record '{consent_record_id}' is not bound to voice_id '{voice_id}'."
            )
        if require_outbound_telephony and not record.outbound_telephony_approved:
            raise SpeechConsentError(
                f"Consent record '{consent_record_id}' is not approved for outbound telephony."
            )
        return record


@dataclass
class ManagedSessionState:
    context: VoiceSessionContext
    root_cancellation: CancellationContext
    input_queue: asyncio.Queue[AudioInputFrame]
    output_queue: asyncio.Queue[AudioOutputFrame]
    transcript_history: List[str] = field(default_factory=list)
    active_turn_cancellation: Optional[CancellationContext] = None
    last_sequence_in: int = -1


_ALLOWED_TRANSITIONS: Dict[SessionLifecycleState, Tuple[SessionLifecycleState, ...]] = {
    SessionLifecycleState.INITIALIZING: (SessionLifecycleState.ACTIVE, SessionLifecycleState.DRAINING, SessionLifecycleState.TERMINATED),
    SessionLifecycleState.ACTIVE: (SessionLifecycleState.INTERRUPTED, SessionLifecycleState.DRAINING, SessionLifecycleState.TERMINATED),
    SessionLifecycleState.INTERRUPTED: (SessionLifecycleState.ACTIVE, SessionLifecycleState.DRAINING, SessionLifecycleState.TERMINATED),
    SessionLifecycleState.DRAINING: (SessionLifecycleState.TERMINATED,),
    SessionLifecycleState.TERMINATED: (),
}


class VoiceSessionManager:
    """
    Manages tenant-isolated voice sessions, bounded buffers, explicit lifecycle FSM,
    distributed ownership validation, and concurrency quotas.
    """

    def __init__(
        self,
        config: VoiceEngineConfig,
        *,
        ownership_validator: Optional[OwnershipValidator] = None,
        consent_registry: Optional[VoiceConsentRegistry] = None,
    ) -> None:
        self.config = config
        self._ownership_validator = ownership_validator
        self.consent_registry = consent_registry or VoiceConsentRegistry()
        self._sessions: Dict[Tuple[str, str], ManagedSessionState] = {}
        self._session_tenant_index: Dict[str, str] = {}

    def active_session_count(self, tenant_id: Optional[str] = None) -> int:
        if tenant_id is None:
            return len(self._sessions)
        return sum(1 for (tid, _) in self._sessions if tid == tenant_id)

    def create_session(self, context: VoiceSessionContext) -> ManagedSessionState:
        # Strict mode / commercial or any multi-worker setup requires external validator check
        if self._ownership_validator is not None:
            try:
                is_owner = bool(self._ownership_validator(context.session_id, context.fencing_generation))
            except Exception as exc:
                raise SpeechSessionOwnershipError(
                    f"Session ownership validator failed for '{context.session_id}': {type(exc).__name__}"
                ) from exc
            if not is_owner:
                raise SpeechSessionOwnershipError(
                    f"Session '{context.session_id}' generation {context.fencing_generation} lost distributed ownership."
                )

        existing_tenant = self._session_tenant_index.get(context.session_id)
        if existing_tenant is not None and existing_tenant != context.tenant_id:
            raise SpeechUnauthorizedError(
                f"Cross-tenant collision rejected for session_id '{context.session_id}'."
            )
        key = (context.tenant_id, context.session_id)
        if key in self._sessions:
            raise SpeechSessionOwnershipError(f"Session '{context.session_id}' already active.")

        if self.active_session_count() >= self.config.max_concurrent_sessions_global:
            raise SpeechBackpressureError(
                f"Global concurrent session cap ({self.config.max_concurrent_sessions_global}) reached."
            )
        if self.active_session_count(context.tenant_id) >= self.config.max_concurrent_sessions_per_tenant:
            raise SpeechBackpressureError(
                f"Tenant '{context.tenant_id}' concurrent session cap "
                f"({self.config.max_concurrent_sessions_per_tenant}) reached."
            )

        state = ManagedSessionState(
            context=context,
            root_cancellation=CancellationContext(correlation_id=context.correlation_id),
            input_queue=asyncio.Queue(maxsize=context.max_input_queue_frames),
            output_queue=asyncio.Queue(maxsize=context.max_output_queue_frames),
        )
        self._sessions[key] = state
        self._session_tenant_index[context.session_id] = context.tenant_id
        return state

    def get_session(self, *, tenant_id: str, session_id: str) -> ManagedSessionState:
        bound_tenant = self._session_tenant_index.get(session_id)
        if bound_tenant is not None and bound_tenant != tenant_id:
            raise SpeechUnauthorizedError(
                f"Cross-tenant session access denied for session '{session_id}'."
            )
        state = self._sessions.get((tenant_id, session_id))
        if state is None:
            raise SpeechSessionOwnershipError(f"Session '{session_id}' not found for tenant '{tenant_id}'.")
        self.assert_ownership(state.context)
        return state

    def assert_ownership(self, context: VoiceSessionContext) -> None:
        if self._ownership_validator is None:
            return
        try:
            valid = bool(self._ownership_validator(context.session_id, context.fencing_generation))
        except Exception as exc:
            raise SpeechSessionOwnershipError(
                f"Ownership validator error for '{context.session_id}': {type(exc).__name__}"
            ) from exc
        if not valid:
            raise SpeechSessionOwnershipError(
                f"Stale fencing generation {context.fencing_generation} for session '{context.session_id}'."
            )

    def transition(
        self,
        *,
        tenant_id: str,
        session_id: str,
        new_state: SessionLifecycleState,
    ) -> VoiceSessionContext:
        state = self.get_session(tenant_id=tenant_id, session_id=session_id)
        current = state.context.lifecycle_state
        if new_state not in _ALLOWED_TRANSITIONS[current]:
            raise SpeechSessionOwnershipError(
                f"Invalid lifecycle transition {current.value} -> {new_state.value} for '{session_id}'."
            )
        updated = state.context.model_copy(update={"lifecycle_state": new_state})
        state.context = updated
        return updated

    def enqueue_input_frame(self, frame: AudioInputFrame) -> int:
        state = self.get_session(tenant_id=frame.tenant_id, session_id=frame.session_id)
        if frame.fencing_generation is not None and frame.fencing_generation != state.context.fencing_generation:
            raise SpeechSessionOwnershipError("Frame fencing_generation mismatch.")
        if frame.sequence <= state.last_sequence_in:
            raise SpeechSessionOwnershipError(
                f"Out-of-order input frame sequence {frame.sequence} <= {state.last_sequence_in}."
            )
        try:
            state.input_queue.put_nowait(frame)
        except asyncio.QueueFull as exc:
            raise SpeechBackpressureError(
                f"Input audio queue full ({state.input_queue.maxsize}) for session '{frame.session_id}'."
            ) from exc
        state.last_sequence_in = frame.sequence
        return state.input_queue.qsize()

    def enqueue_output_frame(self, frame: AudioOutputFrame) -> int:
        state = self.get_session(tenant_id=frame.tenant_id, session_id=frame.session_id)
        try:
            state.output_queue.put_nowait(frame)
        except asyncio.QueueFull as exc:
            raise SpeechBackpressureError(
                f"Output audio queue full ({state.output_queue.maxsize}) for session '{frame.session_id}'."
            ) from exc
        return state.output_queue.qsize()

    def drain_output_frames(self, *, tenant_id: str, session_id: str) -> List[AudioOutputFrame]:
        state = self.get_session(tenant_id=tenant_id, session_id=session_id)
        frames: List[AudioOutputFrame] = []
        while not state.output_queue.empty():
            frames.append(state.output_queue.get_nowait())
        return frames

    def close_session(self, *, tenant_id: str, session_id: str, reason: str = "SESSION_CLOSED") -> None:
        state = self._sessions.pop((tenant_id, session_id), None)
        if state is None:
            return
        self._session_tenant_index.pop(session_id, None)
        state.root_cancellation.cancel(reason=reason, requested_by="session_manager")
        if state.active_turn_cancellation is not None:
            state.active_turn_cancellation.cancel(reason=reason, requested_by="session_manager")
        # Securely clear in-memory buffers on teardown
        while not state.input_queue.empty():
            state.input_queue.get_nowait()
        while not state.output_queue.empty():
            state.output_queue.get_nowait()
        state.transcript_history.clear()
        state.context = state.context.model_copy(update={"lifecycle_state": SessionLifecycleState.TERMINATED})


class NexusVoiceRuntime:
    """
    Coordinates bounded streaming STT, LLM turn invocation, streaming TTS,
    barge-in cancellation, and PII-safe observability per session.
    """

    def __init__(
        self,
        *,
        config: VoiceEngineConfig,
        registry: SpeechEngineRegistry,
        session_manager: VoiceSessionManager,
        observability: Optional[VoiceObservabilityCollector] = None,
    ) -> None:
        self.config = config
        self.registry = registry
        self.session_manager = session_manager
        self.observability = observability or VoiceObservabilityCollector()

    async def start_session(
        self,
        context: VoiceSessionContext,
        *,
        stt_engine_id: str,
    ) -> ManagedSessionState:
        stt = self.registry.get_stt(stt_engine_id)
        managed = self.session_manager.create_session(context)
        try:
            await asyncio.wait_for(
                stt.open_stream(managed.context, managed.root_cancellation),
                timeout=self.config.stt_timeout_ms / 1000.0,
            )
            self.session_manager.transition(
                tenant_id=context.tenant_id,
                session_id=context.session_id,
                new_state=SessionLifecycleState.ACTIVE,
            )
            return managed
        except asyncio.TimeoutError as exc:
            self.session_manager.close_session(
                tenant_id=context.tenant_id,
                session_id=context.session_id,
                reason="STT_OPEN_TIMEOUT",
            )
            raise SpeechTimeoutError(f"STT open_stream timed out for '{stt_engine_id}'.") from exc
        except Exception:
            self.session_manager.close_session(
                tenant_id=context.tenant_id,
                session_id=context.session_id,
                reason="STT_OPEN_FAILED",
            )
            raise

    async def push_audio(
        self,
        frame: AudioInputFrame,
        *,
        stt_engine_id: str,
    ) -> int:
        managed = self.session_manager.get_session(
            tenant_id=frame.tenant_id,
            session_id=frame.session_id,
        )
        qsize = self.session_manager.enqueue_input_frame(frame)
        stt = self.registry.get_stt(stt_engine_id)
        try:
            queued_frame = managed.input_queue.get_nowait()
            await asyncio.wait_for(
                stt.push_frame(queued_frame, managed.root_cancellation),
                timeout=self.config.stt_timeout_ms / 1000.0,
            )
            return qsize
        except asyncio.TimeoutError as exc:
            raise SpeechTimeoutError(f"STT push_frame timed out for '{stt_engine_id}'.") from exc

    async def trigger_barge_in(
        self,
        *,
        tenant_id: str,
        session_id: str,
        reason: str = "USER_BARGE_IN",
    ) -> Optional[float]:
        """Cancels any active turn stream and clears queued outbound audio."""
        managed = self.session_manager.get_session(tenant_id=tenant_id, session_id=session_id)
        turn_cancel = managed.active_turn_cancellation
        if managed.context.lifecycle_state == SessionLifecycleState.ACTIVE:
            self.session_manager.transition(
                tenant_id=tenant_id,
                session_id=session_id,
                new_state=SessionLifecycleState.INTERRUPTED,
            )
        if turn_cancel is not None:
            turn_cancel.cancel(reason=reason, requested_by="barge_in")
        while not managed.output_queue.empty():
            managed.output_queue.get_nowait()
        if turn_cancel is not None:
            turn_cancel.mark_completed()
            return turn_cancel.cancellation_latency_ms()
        return 0.0

    async def run_turn(
        self,
        *,
        session: VoiceSessionContext,
        stt_engine_id: str,
        tts_engine_id: str,
        tts_voice_id: str,
        llm_callback: LLMTurnCallback,
        is_cloned_voice: bool = False,
        consent_record_id: Optional[str] = None,
    ) -> Tuple[List[AudioOutputFrame], SpeechUsageMetrics]:
        """
        Executes a full streaming voice turn:
        STT endpointing -> redacted transcript -> LLM generation -> streaming TTS -> output frames.
        """
        managed = self.session_manager.get_session(
            tenant_id=session.tenant_id,
            session_id=session.session_id,
        )
        if is_cloned_voice:
            self.session_manager.consent_registry.assert_valid(
                tenant_id=session.tenant_id,
                consent_record_id=consent_record_id,
                voice_id=tts_voice_id,
            )

        stt: StreamingSTTEngine = self.registry.get_stt(stt_engine_id)
        tts: StreamingTTSEngine = self.registry.get_tts(tts_engine_id)

        turn_cancel = CancellationContext(
            correlation_id=f"{session.correlation_id}-turn-{uuid.uuid4().hex[:8]}",
            parent=managed.root_cancellation,
        )
        managed.active_turn_cancellation = turn_cancel
        if managed.context.lifecycle_state == SessionLifecycleState.INTERRUPTED:
            self.session_manager.transition(
                tenant_id=session.tenant_id,
                session_id=session.session_id,
                new_state=SessionLifecycleState.ACTIVE,
            )

        turn_start_ns = time.monotonic_ns()
        final_text = ""
        stt_latency_ms: Optional[float] = None

        try:
            async def _collect_stt() -> str:
                nonlocal stt_latency_ms
                collected = ""
                async for res in stt.stream_results(managed.context, turn_cancel):
                    if turn_cancel.is_cancelled:
                        break
                    if res.is_final:
                        redacted, _, _ = redact_transcript_for_telemetry(res.text)
                        collected = redacted
                        stt_latency_ms = res.processing_latency_ms or (
                            (time.monotonic_ns() - turn_start_ns) / 1_000_000.0
                        )
                        if res.end_of_turn:
                            break
                return collected

            final_text = await asyncio.wait_for(
                _collect_stt(),
                timeout=self.config.stt_timeout_ms / 1000.0,
            )
        except asyncio.TimeoutError as exc:
            turn_cancel.cancel(reason="STT_TIMEOUT", requested_by="runtime")
            raise SpeechTimeoutError(f"STT timed out after {self.config.stt_timeout_ms}ms.") from exc

        _, transcript_hash, _ = redact_transcript_for_telemetry(final_text)
        managed.transcript_history.append(final_text)

        if turn_cancel.is_cancelled:
            turn_cancel.mark_completed()
            stt_mode = resolve_engine_transport_mode(stt)
            tts_mode = resolve_engine_transport_mode(tts)
            llm_mode = getattr(llm_callback, "_transport_mode", TransportMode.INJECTED)
            turn_mode = aggregate_transport_mode(stt_mode, tts_mode, llm_mode)
            metrics = SpeechUsageMetrics(
                tenant_id=session.tenant_id,
                agent_id=session.agent_id,
                session_id=session.session_id,
                correlation_id=session.correlation_id,
                operation=EngineOperation.STREAMING_TTS,
                engine_id=tts_engine_id,
                model_id=tts.capabilities().provider_name,
                is_mock=tts.capabilities().is_mock or turn_mode == TransportMode.MOCK,
                transport_mode=turn_mode,
                stt_latency_ms=stt_latency_ms,
                cancellation_latency_ms=turn_cancel.cancellation_latency_ms(),
                queue_depth=managed.output_queue.qsize(),
                redacted_transcript_hash=transcript_hash,
            )
            self.observability.record(metrics)
            return [], metrics

        llm_start_ns = time.monotonic_ns()
        reply_text = await llm_callback(managed.context, final_text, turn_cancel)
        llm_ttft_ms = (time.monotonic_ns() - llm_start_ns) / 1_000_000.0

        req = SpeechGenerationRequest(
            tenant_id=session.tenant_id,
            agent_id=session.agent_id,
            session_id=session.session_id,
            correlation_id=session.correlation_id,
            utterance_id=f"utt-{uuid.uuid4().hex[:10]}",
            text=reply_text,
            engine_id=tts_engine_id,
            voice_id=tts_voice_id,
            target_sample_rate=session.sample_rate,
            is_cloned_voice=is_cloned_voice,
            consent_record_id=consent_record_id,
            timeout_ms=self.config.tts_timeout_ms,
            allow_fallback=False,
            fencing_generation=session.fencing_generation,
        )

        tts_start_ns = time.monotonic_ns()
        first_audio_ms: Optional[float] = None
        last_rtf: Optional[float] = None
        out_frames: List[AudioOutputFrame] = []

        async def _collect_tts() -> None:
            nonlocal first_audio_ms, last_rtf
            async for chunk in tts.synthesize_stream(req, managed.context, turn_cancel):
                self.session_manager.assert_ownership(managed.context)
                if turn_cancel.is_cancelled:
                    break
                if chunk.error_code:
                    raise SpeechProviderFailureError(
                        f"TTS engine '{tts_engine_id}' failed: {chunk.error_code}"
                    )
                if first_audio_ms is None:
                    first_audio_ms = chunk.ttfa_ms if chunk.ttfa_ms is not None else (
                        (time.monotonic_ns() - tts_start_ns) / 1_000_000.0
                    )
                if chunk.rtf is not None:
                    last_rtf = chunk.rtf
                frame = AudioOutputFrame(
                    tenant_id=session.tenant_id,
                    session_id=session.session_id,
                    correlation_id=session.correlation_id,
                    utterance_id=req.utterance_id,
                    sequence=chunk.sequence,
                    timestamp_ns=chunk.timestamp_ns,
                    sample_rate=chunk.sample_rate,
                    channels=chunk.channels,
                    encoding=chunk.encoding,
                    frame_duration_ms=chunk.frame_duration_ms,
                    data=chunk.audio_bytes,
                    is_final=chunk.is_final,
                    ttfa_ms=first_audio_ms if len(out_frames) == 0 else None,
                    fencing_generation=session.fencing_generation,
                )
                self.session_manager.enqueue_output_frame(frame)
                out_frames.append(frame)

        try:
            await asyncio.wait_for(
                _collect_tts(),
                timeout=req.timeout_ms / 1000.0,
            )
        except asyncio.TimeoutError as exc:
            turn_cancel.cancel(reason="TTS_TIMEOUT", requested_by="runtime")
            raise SpeechTimeoutError(f"TTS timed out after {req.timeout_ms}ms.") from exc
        finally:
            if turn_cancel.is_cancelled:
                turn_cancel.mark_completed()
            managed.active_turn_cancellation = None

        tts_total_ms = (time.monotonic_ns() - tts_start_ns) / 1_000_000.0
        end_to_end_ms = (time.monotonic_ns() - turn_start_ns) / 1_000_000.0
        stt_mode = resolve_engine_transport_mode(stt)
        tts_mode = resolve_engine_transport_mode(tts)
        llm_mode = getattr(llm_callback, "_transport_mode", TransportMode.INJECTED)
        turn_mode = aggregate_transport_mode(stt_mode, tts_mode, llm_mode)
        metrics = SpeechUsageMetrics(
            tenant_id=session.tenant_id,
            agent_id=session.agent_id,
            session_id=session.session_id,
            correlation_id=session.correlation_id,
            operation=EngineOperation.STREAMING_TTS,
            engine_id=tts_engine_id,
            model_id=tts.capabilities().provider_name,
            is_mock=tts.capabilities().is_mock or turn_mode == TransportMode.MOCK,
            transport_mode=turn_mode,
            ttfa_ms=first_audio_ms,
            stt_latency_ms=stt_latency_ms,
            llm_ttft_ms=llm_ttft_ms,
            tts_latency_ms=tts_total_ms,
            end_to_end_turn_ms=end_to_end_ms,
            rtf=last_rtf,
            cancellation_latency_ms=turn_cancel.cancellation_latency_ms(),
            queue_depth=managed.output_queue.qsize(),
            redacted_transcript_hash=transcript_hash,
        )
        self.observability.record(metrics)
        return out_frames, metrics

    async def end_session(
        self,
        *,
        tenant_id: str,
        session_id: str,
        stt_engine_id: str,
        reason: str = "NORMAL_END",
    ) -> None:
        managed = self.session_manager.get_session(tenant_id=tenant_id, session_id=session_id)
        try:
            self.session_manager.transition(
                tenant_id=tenant_id,
                session_id=session_id,
                new_state=SessionLifecycleState.DRAINING,
            )
        except SpeechSessionOwnershipError:
            pass
        stt = self.registry.get_stt(stt_engine_id)
        await stt.close_stream(managed.context)
        self.session_manager.close_session(tenant_id=tenant_id, session_id=session_id, reason=reason)
