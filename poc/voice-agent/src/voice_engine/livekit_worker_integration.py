"""
Additive LiveKit Worker Lifecycle Integration for Nexus Real-Time Voice Engine (Phase 3C.3).

Connects the Phase 3C.2 speech pipeline, provider adapters, ModelManager, PostgreSQL
session ownership validator, `MediaEgressGate`, and singleton `VoiceEngineMetricsExporter`
without modifying any protected Phase 3B module.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import psutil

from src.core.agent_config import resolve_authorized_agent_config
from src.core.egress_gate import EgressSendResult, MediaEgressGate
from src.core.model_manager import ChatRequest, ChatResponse, ToolCall
from src.voice_engine.audio_streaming import AudioStreamingPipeline
from src.voice_engine.clause_chunker import ClauseChunk, ClauseChunkerConfig, ClauseSpeechChunker
from src.voice_engine.contracts import (
    AudioEncoding,
    AudioOutputFrame,
    CancellationContext,
    EngineOperation,
    SessionLifecycleState,
    SpeechGenerationRequest,
    SpeechRecognitionResult,
    SpeechUsageMetrics,
    TransportMode,
    VoiceEngineConfig,
    VoiceSessionContext,
)
from src.voice_engine.interfaces import (
    IncrementalTTSSession,
    SpeechBackpressureError,
    SpeechConsentError,
    SpeechEngineRegistry,
    SpeechLicenseBlockedError,
    SpeechProviderFailureError,
    SpeechSessionOwnershipError,
    SpeechTimeoutError,
    SpeechUnauthorizedError,
    StreamingSTTEngine,
    StreamingTTSEngine,
)
from src.voice_engine.livekit_bridge import LiveKitAudioSourcePort, LiveKitVoiceEngineBridge
from src.voice_engine.metrics_exporter import (
    VoiceEngineMetricsExporter,
    get_voice_engine_metrics_exporter,
)
from src.voice_engine.observability import (
    VoiceObservabilityCollector,
    redact_transcript_for_telemetry,
)
from src.voice_engine.postgres_persistence import PostgresSessionOwnershipValidator
from src.voice_engine.provider_adapters import (
    aggregate_transport_mode,
    resolve_engine_transport_mode,
    resolve_llm_transport_mode,
)
from src.voice_engine.qualification_guardrails import (
    DEEPGRAM_NOVA3_MONOLINGUAL_PAYG_USD_PER_MIN,
    CartesiaCreditBudgetConfig,
    CartesiaSessionCreditTracker,
    GuardrailErrorCode,
    LiveConnectionPermit,
    QualificationGuardrailError,
    ReservationOutcome,
    SandboxBudgetProfile,
    SandboxGuardrailController,
    bind_cartesia_session_tracker,
    bind_live_connection_permit,
    compute_deepgram_max_request_cost_usd,
    issue_live_connection_permit,
    settle_live_permit,
)
from src.voice_engine.session_manager import VoiceSessionManager


@dataclass(frozen=True)
class StageTimingBreakdown:
    """Per-turn stage latency and resource breakdown (mock timings clearly flagged)."""

    audio_frame_processing_ms: float
    stt_delivery_ms: float
    llm_ttft_ms: float
    tts_first_chunk_ms: Optional[float]
    livekit_publish_ms: float
    complete_turn_ms: float
    queue_depth: int
    memory_mb: float
    is_mock: bool
    utterance_id: str
    transport_mode: TransportMode = TransportMode.INJECTED
    stt_transport_mode: TransportMode = TransportMode.INJECTED
    tts_transport_mode: TransportMode = TransportMode.INJECTED
    llm_transport_mode: TransportMode = TransportMode.INJECTED
    streaming_llm_used: bool = False
    first_llm_delta_ms: Optional[float] = None
    first_clause_emitted_ms: Optional[float] = None
    first_livekit_pub_ms: Optional[float] = None
    clauses_emitted: int = 0
    discarded_chars_on_cancel: int = 0
    tts_session_mode: str = "SINGLE_SHOT"
    llm_settlement_status: Optional[str] = None
    requested_tool_call_ids: Tuple[str, ...] = ()


@dataclass(frozen=True)
class BargeInLatencyBreakdown:
    """Multi-layer barge-in cancellation breakdown measured in milliseconds."""

    audio_source_flush_ms: float
    pipeline_flush_ms: float
    adapter_cancel_ms: float
    total_barge_in_ms: float
    flushed_frames: int
    interrupted_utterance_id: Optional[str]


@dataclass(frozen=True)
class WorkerSessionSpec:
    """Explicit configuration for one isolated worker voice session (no silent defaults)."""

    tenant_id: str
    agent_id: str
    session_id: str
    correlation_id: str
    principal_id: str
    stt_engine_id: str
    tts_engine_id: str
    tts_voice_id: str
    fencing_generation: int = 1
    carrier: str = "livekit"
    call_sid: Optional[str] = None
    owner_id: str = "worker-1"
    model_id: Optional[str] = None
    credential_mode: Optional[str] = None
    system_prompt: str = "You are a helpful, secure Nexus AI voice assistant."
    input_sample_rate: int = 16000
    output_sample_rate: int = 24000
    max_queue_frames: int = 32
    stt_timeout_ms: int = 5000
    tts_timeout_ms: int = 5000
    shutdown_timeout_sec: float = 2.0
    strict_mode: bool = True
    is_cloned_voice: bool = False
    consent_record_id: Optional[str] = None
    require_eviction_confirmed: bool = True
    enable_streaming_llm: bool = False
    llm_max_tokens: int = 1024
    clause_chunker_config: Optional[ClauseChunkerConfig] = None
    max_clause_queue_size: int = 16
    llm_transport_mode_override: Optional[TransportMode] = None
    require_live_only: bool = False
    stt_max_duration_sec: float = 300.0
    stt_pricing_usd_per_request: Optional[float] = None
    tts_pricing_usd_per_request: Optional[float] = None
    env_mapping: Optional[Mapping[str, str]] = None
    sandbox_budget_profile: Optional[SandboxBudgetProfile] = None
    cartesia_verified_remaining_credits: Optional[int] = None


class LiveKitVoiceEngineWorkerSession:
    """
    Executes the complete isolated real-time voice loop for one LiveKit session:
    Inbound audio -> AudioStreamingPipeline -> StreamingSTTEngine -> ModelManager
    -> StreamingTTSEngine -> LiveKitVoiceEngineBridge (MediaEgressGate).
    """

    def __init__(
        self,
        *,
        spec: WorkerSessionSpec,
        registry: SpeechEngineRegistry,
        session_manager: VoiceSessionManager,
        audio_source: LiveKitAudioSourcePort,
        model_manager: Optional[Any] = None,
        model_repo: Optional[Any] = None,
        telephony_repo: Optional[Any] = None,
        consent_repo: Optional[Any] = None,
        ownership_validator: Optional[Callable[[str, int], bool]] = None,
        observability: Optional[VoiceObservabilityCollector] = None,
        metrics_exporter: Optional[VoiceEngineMetricsExporter] = None,
        frame_builder: Optional[Callable[[bytes, int, int], Any]] = None,
        guarded_runtime: Optional[Any] = None,
        guardrail_controller: Optional[SandboxGuardrailController] = None,
    ) -> None:
        clean_tenant = (spec.tenant_id or "").strip()
        clean_agent = (spec.agent_id or "").strip()
        if not clean_tenant or (spec.strict_mode and clean_tenant == "tenant-default"):
            raise SpeechUnauthorizedError("Verified non-default tenant_id is required.")
        if not clean_agent:
            raise SpeechUnauthorizedError("Verified agent_id is required.")
        if "voicestudio" in spec.stt_engine_id.lower() or "voicestudio" in spec.tts_engine_id.lower():
            raise SpeechLicenseBlockedError(
                "VoiceStudio is excluded from live real-time worker sessions."
            )

        self.spec = spec
        self.registry = registry
        self.session_manager = session_manager
        self.audio_source = audio_source
        self.model_manager = model_manager
        self.guarded_runtime = guarded_runtime
        self.guardrail_controller: Optional[SandboxGuardrailController] = (
            guardrail_controller or getattr(guarded_runtime, "guardrail_controller", None)
        )
        self.consent_repo = consent_repo or session_manager.consent_registry
        if spec.enable_streaming_llm and self.guarded_runtime is None:
            raise SpeechUnauthorizedError(
                "GuardedOpenRouterRuntime is required when spec.enable_streaming_llm=True; "
                "unguarded ModelManager streaming or non-streaming fallback is prohibited."
            )

        # Wire Cartesia session credit tracker from sandbox_budget_profile if provided
        self._cartesia_credit_tracker: Optional[CartesiaSessionCreditTracker] = None
        if spec.sandbox_budget_profile is not None:
            if self.guardrail_controller is not None:
                cfg = spec.sandbox_budget_profile.to_cartesia_credit_config(
                    verified_remaining_credits=spec.cartesia_verified_remaining_credits,
                    require_verified_balance_for_live=True,
                )
                self._cartesia_credit_tracker = self.guardrail_controller.configure_cartesia_session_budget(
                    tenant_id=clean_tenant,
                    session_id=spec.session_id,
                    config=cfg,
                )
        self.observability = observability or VoiceObservabilityCollector()
        self.metrics_exporter = metrics_exporter or get_voice_engine_metrics_exporter()

        # Resolve authorized agent config from ModelRepo/ModelManager when provided
        resolved_prompt = spec.system_prompt
        resolved_model_id = spec.model_id
        resolved_cred_mode = spec.credential_mode
        if model_repo is not None:
            auth_cfg = resolve_authorized_agent_config(
                tenant_id=clean_tenant,
                agent_id=clean_agent,
                model_repo=model_repo,
                model_manager=model_manager,
                strict_mode=spec.strict_mode,
            )
            resolved_prompt = auth_cfg.system_prompt
            resolved_model_id = auth_cfg.model_id
            resolved_cred_mode = auth_cfg.credential_mode
        elif spec.strict_mode and model_manager is not None and (not resolved_model_id or not resolved_cred_mode):
            raise SpeechUnauthorizedError(
                "Explicit model_id and credential_mode are required when strict_mode=True."
            )

        self.system_prompt = resolved_prompt
        self.model_id = resolved_model_id
        self.credential_mode = resolved_cred_mode

        # Resolve providers explicitly (fail closed; no silent fallback)
        self.stt: StreamingSTTEngine = registry.get_stt(spec.stt_engine_id)
        self.tts: StreamingTTSEngine = registry.get_tts(spec.tts_engine_id)

        # Single authoritative ownership validator shared by SessionManager, Pipeline & MediaEgressGate
        if ownership_validator is not None:
            self._ownership_validator: Optional[Callable[[str, int], bool]] = ownership_validator
        elif telephony_repo is not None:
            self._ownership_validator = PostgresSessionOwnershipValidator(telephony_repo).make_validator(
                tenant_id=clean_tenant,
                carrier=spec.carrier,
                call_sid=spec.call_sid or spec.session_id,
                owner_id=spec.owner_id,
                require_eviction_confirmed=spec.require_eviction_confirmed,
            )
        else:
            self._ownership_validator = session_manager._ownership_validator

        self.context = VoiceSessionContext(
            tenant_id=clean_tenant,
            agent_id=clean_agent,
            session_id=spec.session_id,
            correlation_id=spec.correlation_id,
            principal_id=spec.principal_id,
            fencing_generation=spec.fencing_generation,
            ownership_authority="postgres_lease_fenced",
            sample_rate=spec.input_sample_rate,
            max_input_queue_frames=spec.max_queue_frames,
            max_output_queue_frames=spec.max_queue_frames,
            recording_consent_id=spec.consent_record_id,
        )

        self._active = False
        self._closed = False
        self._close_lock = asyncio.Lock()
        self._turn_lock = asyncio.Lock()
        self._barge_in_lock = asyncio.Lock()

        self.publication_gate = MediaEgressGate(
            carrier="livekit",
            session_active_check=self._is_session_active,
            send_timeout_sec=spec.tts_timeout_ms / 1000.0,
            drain_timeout_sec=spec.shutdown_timeout_sec,
            fencing_generation=spec.fencing_generation,
            generation_validator=(
                (lambda gen: self._check_ownership_generation(gen))
                if self._ownership_validator is not None
                else None
            ),
            strict_mode=spec.strict_mode,
            require_generation_validator=self._ownership_validator is not None,
        )

        self.pipeline = AudioStreamingPipeline(
            tenant_id=clean_tenant,
            session_id=spec.session_id,
            correlation_id=spec.correlation_id,
            fencing_generation=spec.fencing_generation,
            internal_sample_rate=spec.input_sample_rate,
            max_input_queue_frames=spec.max_queue_frames,
            max_output_queue_frames=spec.max_queue_frames,
            ownership_validator=self._ownership_validator,
        )

        self.bridge = LiveKitVoiceEngineBridge(
            session=self.context,
            pipeline=self.pipeline,
            publication_gate=self.publication_gate,
            audio_source=audio_source,
            frame_builder=frame_builder or (lambda b, sr, ch: {"bytes": b, "sample_rate": sr, "channels": ch}),
        )

        self.transcripts: List[SpeechRecognitionResult] = []
        self.published_frames: List[AudioOutputFrame] = []
        self.turn_timings: List[StageTimingBreakdown] = []
        self.barge_in_breakdowns: List[BargeInLatencyBreakdown] = []
        self.streaming_settlements: List[Any] = []
        self.emitted_clauses: List[ClauseChunk] = []
        self.requested_tool_calls: List[ToolCall] = []
        self.cleanup_errors: List[str] = []

        self._managed_state = None
        self._stt_feeder_task: Optional[asyncio.Task[None]] = None
        self._stt_loop_task: Optional[asyncio.Task[None]] = None
        self._active_turn_task: Optional[asyncio.Task[None]] = None
        self._active_turn_cancel: Optional[CancellationContext] = None
        self._active_utterance_id: Optional[str] = None
        self._last_frame_ingest_ms: float = 0.0
        self._last_turn_completed_evt = asyncio.Event()
        self._turns_finished_count = 0
        self._stt_permit: Optional[LiveConnectionPermit] = None
        self._stt_started_monotonic: Optional[float] = None
        self._stt_slot_acquired: bool = False
        self._stt_errored: bool = False

    @staticmethod
    def _provider_base_key(engine: Any) -> str:
        raw = str(engine.capabilities().provider_name or "").strip().lower()
        return raw.split(":", 1)[0].strip() or raw

    def _should_guard_engine(self, engine: Any, explicit_price: Optional[float]) -> bool:
        mode = resolve_engine_transport_mode(engine)
        if mode == TransportMode.LIVE or bool(getattr(engine, "_require_guardrail", False)):
            return True
        if self.spec.require_live_only:
            return True
        if self.guardrail_controller is not None and explicit_price is not None:
            return True
        return False

    def _assert_qualification_transports(self) -> Tuple[TransportMode, TransportMode]:
        stt_mode = resolve_engine_transport_mode(self.stt)
        tts_mode = resolve_engine_transport_mode(self.tts)
        if self.spec.require_live_only:
            for comp_name, mode in (("stt", stt_mode), ("tts", tts_mode)):
                if mode != TransportMode.LIVE:
                    raise QualificationGuardrailError(
                        GuardrailErrorCode.MOCK_FALLBACK_PROHIBITED,
                        f"Qualification LIVE_ONLY rejects {comp_name} transport '{mode.value}'.",
                    )
            if self.model_manager is not None and self.model_id:
                llm_mode = self.spec.llm_transport_mode_override or resolve_llm_transport_mode(
                    self.model_manager, self.model_id
                )
                if llm_mode != TransportMode.LIVE:
                    raise QualificationGuardrailError(
                        GuardrailErrorCode.MOCK_FALLBACK_PROHIBITED,
                        f"Qualification LIVE_ONLY rejects llm transport '{llm_mode.value}'.",
                    )
        return stt_mode, tts_mode

    def _issue_tts_turn_permit(self, operation: str) -> Optional[LiveConnectionPermit]:
        tts_mode = resolve_engine_transport_mode(self.tts)
        if not self._should_guard_engine(self.tts, self.spec.tts_pricing_usd_per_request):
            return None
        if self.guardrail_controller is None:
            raise QualificationGuardrailError(
                GuardrailErrorCode.LIVE_EXECUTION_DISABLED,
                "Shared SandboxGuardrailController is required before opening TTS connection.",
            )
        tts_prov = self._provider_base_key(self.tts)
        return issue_live_connection_permit(
            self.guardrail_controller,
            provider=tts_prov,
            operation=operation,
            tenant_id=self.context.tenant_id,
            session_id=self.context.session_id,
            transport_mode=tts_mode,
            explicit_estimated_cost_usd=self.spec.tts_pricing_usd_per_request,
            is_prompt=False,
            env_mapping=self.spec.env_mapping,
            require_live_mode_only=self.spec.require_live_only,
        )

    def _is_session_active(self) -> bool:
        return self._active and not self._closed and not self.pipeline.root_cancellation.is_cancelled

    def _check_ownership_generation(self, expected_gen: int) -> bool:
        if self._ownership_validator is None:
            return True
        try:
            return bool(self._ownership_validator(self.spec.session_id, int(expected_gen)))
        except Exception:
            return False

    def _assert_ownership_or_close(self) -> None:
        if self._closed:
            raise SpeechSessionOwnershipError("Worker session is closed.")
        if self._ownership_validator is not None:
            if not self._check_ownership_generation(self.spec.fencing_generation):
                self.publication_gate.begin_fence(reason="OWNERSHIP_LOST")
                raise SpeechSessionOwnershipError(
                    f"Session '{self.spec.session_id}' failed distributed ownership check "
                    f"(gen={self.spec.fencing_generation})."
                )

    async def start(self) -> None:
        self._assert_ownership_or_close()
        stt_mode, _ = self._assert_qualification_transports()

        stt_guard_required = self._should_guard_engine(
            self.stt, self.spec.stt_pricing_usd_per_request
        )
        if stt_guard_required:
            if self.guardrail_controller is None:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.LIVE_EXECUTION_DISABLED,
                    "Shared SandboxGuardrailController is required before opening STT stream.",
                )
            stt_prov = self._provider_base_key(self.stt)
            stt_est = self.spec.stt_pricing_usd_per_request
            if stt_est is None and stt_prov == "deepgram":
                bounded_sec = min(
                    float(self.spec.stt_max_duration_sec),
                    float(self.guardrail_controller.config.max_duration_sec),
                )
                stt_est = compute_deepgram_max_request_cost_usd(max_stream_duration_sec=bounded_sec)
            self.guardrail_controller.acquire_session_slot(self.context.session_id)
            self._stt_slot_acquired = True
            try:
                self._stt_permit = issue_live_connection_permit(
                    self.guardrail_controller,
                    provider=stt_prov,
                    operation="stt_session",
                    tenant_id=self.context.tenant_id,
                    session_id=self.context.session_id,
                    transport_mode=stt_mode,
                    explicit_estimated_cost_usd=stt_est,
                    is_prompt=False,
                    ttl_sec=self.spec.stt_max_duration_sec,
                    env_mapping=self.spec.env_mapping,
                    require_live_mode_only=self.spec.require_live_only,
                )
            except Exception:
                self.guardrail_controller.release_session_slot(self.context.session_id)
                self._stt_slot_acquired = False
                raise

        managed = self.session_manager.create_session(self.context)
        self._managed_state = managed
        try:
            with bind_live_connection_permit(self._stt_permit):
                await asyncio.wait_for(
                    self.stt.open_stream(self.context, self.pipeline.root_cancellation),
                    timeout=self.spec.stt_timeout_ms / 1000.0,
                )
            self._stt_started_monotonic = time.monotonic()
            self.session_manager.transition(
                tenant_id=self.context.tenant_id,
                session_id=self.context.session_id,
                new_state=SessionLifecycleState.ACTIVE,
            )
            self._active = True
            self._stt_feeder_task = asyncio.create_task(self._feed_stt_frames())
            self._stt_loop_task = asyncio.create_task(self._consume_stt_results())
            self.metrics_exporter.set_session_counts(
                provider=self.spec.tts_engine_id,
                active_sessions=self.session_manager.active_session_count(),
                active_streams=1,
            )
        except Exception as exc:
            self._stt_errored = True
            if self._stt_permit is not None:
                if isinstance(exc, (SpeechTimeoutError, asyncio.TimeoutError)):
                    out = ReservationOutcome.TIMEOUT
                elif isinstance(exc, asyncio.CancelledError):
                    out = ReservationOutcome.CANCELLED
                elif not self._stt_permit.dispatched:
                    out = ReservationOutcome.FAILED_BEFORE_DISPATCH
                else:
                    out = ReservationOutcome.AMBIGUOUS
                settle_live_permit(
                    self._stt_permit,
                    outcome=out,
                    connection_outcome=f"STARTUP_FAILED:{type(exc).__name__}",
                    rejection_reason=str(exc),
                )
            await self.shutdown(reason="STARTUP_FAILED")
            raise

    async def _feed_stt_frames(self) -> None:
        """Drains bounded `pipeline.input_queue` into `stt.push_frame` preserving backpressure."""
        try:
            while self._is_session_active():
                try:
                    queued = await asyncio.wait_for(self.pipeline.input_queue.get(), timeout=0.05)
                except asyncio.TimeoutError:
                    continue
                await asyncio.wait_for(
                    self.stt.push_frame(queued, self.pipeline.root_cancellation),
                    timeout=self.spec.stt_timeout_ms / 1000.0,
                )
        except asyncio.CancelledError:
            pass
        except asyncio.TimeoutError:
            self.metrics_exporter.record_error(
                provider=self.spec.stt_engine_id,
                operation="streaming_stt",
                result="timeout",
            )
            self.cleanup_errors.append("stt_feeder:SpeechTimeoutError")
        except Exception as exc:
            self.metrics_exporter.record_error(
                provider=self.spec.stt_engine_id,
                operation="streaming_stt",
                result="provider_error",
            )
            self.cleanup_errors.append(f"stt_feeder:{type(exc).__name__}")

    async def push_inbound_audio(
        self,
        frame: Any,
        *,
        frame_duration_ms: int = 20,
        wait_for_stt_drain: bool = True,
    ) -> float:
        """Accepts a LiveKit/PCM frame, validates fencing & bounded queue, and forwards to STT."""
        t0 = time.monotonic_ns()
        try:
            self._assert_ownership_or_close()
            self.bridge.ingest_livekit_frame(frame, frame_duration_ms=frame_duration_ms)
            if wait_for_stt_drain:
                # Allow feeder loop one scheduling yield to flush non-stalled frames
                await asyncio.sleep(0)
            elapsed_ms = (time.monotonic_ns() - t0) / 1_000_000.0
            self._last_frame_ingest_ms = elapsed_ms
            return elapsed_ms
        except SpeechSessionOwnershipError:
            await self.shutdown(reason="RESERVATION_LEASE_LOST")
            raise
        except SpeechBackpressureError:
            self.metrics_exporter.record_error(
                provider=self.spec.stt_engine_id,
                operation="streaming_stt",
                result="backpressure",
            )
            raise

    async def trigger_barge_in(self, *, reason: str = "USER_BARGE_IN") -> BargeInLatencyBreakdown:
        """
        Immediately stops active TTS generation & playback across all 3 layers:
        1. Atomically advances utterance-epoch fence + cancels turn & pipeline so stale frames cannot publish.
        2. Clears queued hardware audio to wake any active AudioSource capture, awaits turn teardown boundedly.
        3. Performs post-teardown audio_source clear ONLY if no newer utterance became active.
        """
        async with self._barge_in_lock:
            total_start = time.monotonic_ns()
            interrupted_utt = self._active_utterance_id

            # Layer 1: Fence utterance epoch & pipeline immediately BEFORE awaiting cleanup
            pipe_t0 = time.monotonic_ns()
            fenced_epoch = self.bridge.invalidate_utterance(interrupted_utt)
            flushed_frames = self.pipeline.flush_on_barge_in()
            pipe_flush_ms = (time.monotonic_ns() - pipe_t0) / 1_000_000.0

            # Layer 2: Cooperative cancellation + initial hardware clear (wakes blocked AudioSource capture)
            adp_t0 = time.monotonic_ns()
            turn_cancel = self._active_turn_cancel
            if turn_cancel is not None:
                turn_cancel.cancel(reason=reason, requested_by="worker_barge_in")

            src_t0 = time.monotonic_ns()
            self.audio_source.clear_queue()

            turn_task = self._active_turn_task
            if turn_task is not None and not turn_task.done() and turn_task is not asyncio.current_task():
                try:
                    await asyncio.wait_for(
                        asyncio.shield(turn_task),
                        timeout=self.spec.shutdown_timeout_sec,
                    )
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    turn_task.cancel()
                    try:
                        await asyncio.wait_for(turn_task, timeout=0.2)
                    except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                        pass

            # Layer 3: Post-drain clear strictly guarded by epoch so newer utterances are never cleared
            if self.bridge.current_epoch == fenced_epoch:
                self.pipeline.drain_output_frames()
                self.audio_source.clear_queue()
            src_flush_ms = (time.monotonic_ns() - src_t0) / 1_000_000.0

            if turn_cancel is not None:
                turn_cancel.mark_completed()
            adp_cancel_ms = (time.monotonic_ns() - adp_t0) / 1_000_000.0
            total_ms = (time.monotonic_ns() - total_start) / 1_000_000.0

            breakdown = BargeInLatencyBreakdown(
                audio_source_flush_ms=round(src_flush_ms, 3),
                pipeline_flush_ms=round(pipe_flush_ms, 3),
                adapter_cancel_ms=round(adp_cancel_ms, 3),
                total_barge_in_ms=round(total_ms, 3),
                flushed_frames=flushed_frames,
                interrupted_utterance_id=interrupted_utt,
            )
            self.barge_in_breakdowns.append(breakdown)
            return breakdown

    async def _consume_stt_results(self) -> None:
        try:
            async for res in self.stt.stream_results(self.context, self.pipeline.root_cancellation):
                if not self._is_session_active():
                    break
                if res.tenant_id != self.context.tenant_id or res.session_id != self.context.session_id:
                    raise SpeechSessionOwnershipError("STT result tenant/session mismatch.")
                if not self._check_ownership_generation(self.spec.fencing_generation):
                    self.publication_gate.begin_fence(reason="OWNERSHIP_LOST")
                    break

                # Transcript text already redacted inside DeepgramStreamingSTT; enforce defensively
                safe_text, _, _ = redact_transcript_for_telemetry(res.text)
                clean_res = res.model_copy(update={"text": safe_text})
                self.transcripts.append(clean_res)

                # Caller speaking while TTS turn is active -> immediate barge-in
                if (
                    clean_res.text.strip()
                    and self._active_turn_task is not None
                    and not self._active_turn_task.done()
                ):
                    await self.trigger_barge_in(reason="CALLER_SPEECH_DETECTED")

                if clean_res.is_final and clean_res.end_of_turn and clean_res.text.strip():
                    self._last_turn_completed_evt.clear()
                    self._active_turn_task = asyncio.create_task(
                        self._execute_voice_turn(
                            user_text=clean_res.text,
                            stt_delivery_ms=clean_res.processing_latency_ms,
                        )
                    )
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self._stt_errored = True
            self.metrics_exporter.record_error(
                provider=self.spec.stt_engine_id,
                operation="streaming_stt",
                result="provider_error",
            )
            self.cleanup_errors.append(f"stt_loop:{type(exc).__name__}")

    async def _invoke_llm(self, user_text: str, turn_cancel: CancellationContext) -> Tuple[str, float]:
        t0 = time.monotonic_ns()
        if self.model_manager is None:
            raise SpeechProviderFailureError("No ModelManager configured for worker session.")
        if self.spec.strict_mode and (not self.model_id or not self.credential_mode):
            raise SpeechUnauthorizedError("Missing explicit model_id or credential_mode.")

        llm_mode = self.spec.llm_transport_mode_override or resolve_llm_transport_mode(
            self.model_manager, self.model_id
        )
        if self.guarded_runtime is None and (
            llm_mode == TransportMode.LIVE
            or self.spec.require_live_only
            or self.guardrail_controller is not None
        ):
            raise QualificationGuardrailError(
                GuardrailErrorCode.LIVE_EXECUTION_DISABLED,
                "GuardedOpenRouterRuntime is required for guarded/LIVE LLM execution.",
            )

        messages = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": user_text},
        ]
        req = ChatRequest(
            messages=messages,
            model_id=self.model_id,
            tenant_id=self.context.tenant_id,
            agent_id=self.context.agent_id,
            credential_mode=self.credential_mode,
            request_id=f"req-{uuid.uuid4().hex[:12]}",
            max_tokens=self.spec.llm_max_tokens,
            is_voice=True,
        )
        if self.guarded_runtime is not None:
            llm_task = asyncio.create_task(
                self.guarded_runtime.execute_chat(
                    req,
                    transport_mode=llm_mode,
                    env_mapping=self.spec.env_mapping,
                )
            )
        else:
            llm_task = asyncio.create_task(self.model_manager.execute_chat_with_fallback(req))
        cancel_task = asyncio.create_task(turn_cancel.wait_cancelled())
        done, pending = await asyncio.wait(
            {llm_task, cancel_task},
            timeout=self.spec.tts_timeout_ms / 1000.0,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for p in pending:
            p.cancel()
            try:
                await p
            except (asyncio.CancelledError, Exception):
                pass
        if turn_cancel.is_cancelled or cancel_task in done:
            return "", (time.monotonic_ns() - t0) / 1_000_000.0
        if not done:
            raise SpeechTimeoutError("ModelManager turn generation timed out.")
        res_obj = llm_task.result()
        resp: ChatResponse = getattr(res_obj, "response", res_obj)
        elapsed_ms = (time.monotonic_ns() - t0) / 1_000_000.0
        return (resp.content or ""), elapsed_ms

    async def _publish_tts_chunk(
        self,
        chunk: Any,
        *,
        utterance_id: str,
        utterance_epoch: int,
        turn_cancel: CancellationContext,
        turn_t0: int,
        first_pub_ms_box: List[Optional[float]],
    ) -> Tuple[bool, float]:
        """Pushes one TTS chunk through bounded AudioStreamingPipeline & epoch-fenced LiveKit bridge."""
        enqueued = self.pipeline.push_tts_chunk(
            chunk,
            output_sample_rate=self.spec.output_sample_rate,
        )
        if not enqueued:
            return False, 0.0
        pub_elapsed = 0.0
        for out_frame in self.pipeline.drain_output_frames():
            if (
                turn_cancel.is_cancelled
                or out_frame.utterance_id != utterance_id
                or not self.bridge.is_utterance_current(utterance_id, utterance_epoch)
            ):
                break
            pub_t0 = time.monotonic_ns()
            res: EgressSendResult = await self.bridge.publish_output_frame(
                out_frame,
                utterance_epoch=utterance_epoch,
            )
            pub_elapsed += (time.monotonic_ns() - pub_t0) / 1_000_000.0
            if not res.completed:
                self.metrics_exporter.record_error(
                    provider=self.spec.tts_engine_id,
                    operation="livekit_publish",
                    result="fenced",
                )
                return False, pub_elapsed
            if first_pub_ms_box[0] is None:
                first_pub_ms_box[0] = (time.monotonic_ns() - turn_t0) / 1_000_000.0
            self.published_frames.append(out_frame)
        return True, pub_elapsed

    async def _execute_voice_turn(self, *, user_text: str, stt_delivery_ms: float) -> None:
        if self.spec.enable_streaming_llm:
            await self._execute_streaming_voice_turn(user_text=user_text, stt_delivery_ms=stt_delivery_ms)
            return
        async with self._turn_lock:
            if not self._is_session_active():
                self._last_turn_completed_evt.set()
                return
            turn_t0 = time.monotonic_ns()
            utterance_id = f"utt-{uuid.uuid4().hex[:10]}"
            turn_cancel = CancellationContext(
                correlation_id=f"{self.spec.correlation_id}-{utterance_id}",
                parent=self.pipeline.root_cancellation,
            )
            self._active_turn_cancel = turn_cancel
            self._active_utterance_id = utterance_id

            try:
                self._assert_ownership_or_close()
                if self.spec.is_cloned_voice:
                    self.consent_repo.assert_valid(
                        tenant_id=self.context.tenant_id,
                        consent_record_id=self.spec.consent_record_id,
                        voice_id=self.spec.tts_voice_id,
                    )

                reply_text, llm_ttft_ms = await self._invoke_llm(user_text, turn_cancel)
                if turn_cancel.is_cancelled or not reply_text.strip() or not self._is_session_active():
                    return

                self.pipeline.begin_utterance(utterance_id)
                utterance_epoch = self.bridge.activate_utterance(utterance_id)
                tts_req = SpeechGenerationRequest(
                    tenant_id=self.context.tenant_id,
                    agent_id=self.context.agent_id,
                    session_id=self.context.session_id,
                    correlation_id=self.context.correlation_id,
                    utterance_id=utterance_id,
                    text=reply_text,
                    engine_id=self.spec.tts_engine_id,
                    voice_id=self.spec.tts_voice_id,
                    target_sample_rate=self.spec.output_sample_rate,
                    is_cloned_voice=self.spec.is_cloned_voice,
                    consent_record_id=self.spec.consent_record_id,
                    timeout_ms=self.spec.tts_timeout_ms,
                    allow_fallback=False,
                    fencing_generation=self.spec.fencing_generation,
                )

                tts_t0 = time.monotonic_ns()
                tts_ttfa_ms: Optional[float] = None
                total_pub_ms = 0.0
                last_rtf: Optional[float] = None
                first_pub_box: List[Optional[float]] = [None]

                tts_permit = self._issue_tts_turn_permit("tts_stream")
                tts_completed = False
                tts_outcome: Optional[ReservationOutcome] = None
                tts_err_reason: Optional[str] = None
                try:
                    with bind_live_connection_permit(tts_permit):
                        with bind_cartesia_session_tracker(self._cartesia_credit_tracker):
                            async for chunk in self.tts.synthesize_stream(tts_req, self.context, turn_cancel):
                                if turn_cancel.is_cancelled or not self._is_session_active():
                                    tts_outcome = ReservationOutcome.CANCELLED
                                    break
                                if not self._check_ownership_generation(self.spec.fencing_generation):
                                    self.publication_gate.begin_fence(reason="OWNERSHIP_LOST")
                                    raise SpeechSessionOwnershipError("Ownership lost during TTS streaming.")
                                if chunk.ttfa_ms is not None and tts_ttfa_ms is None:
                                    tts_ttfa_ms = chunk.ttfa_ms
                                if chunk.rtf is not None:
                                    last_rtf = chunk.rtf

                                ok, chunk_pub_ms = await self._publish_tts_chunk(
                                    chunk,
                                    utterance_id=utterance_id,
                                    utterance_epoch=utterance_epoch,
                                    turn_cancel=turn_cancel,
                                    turn_t0=turn_t0,
                                    first_pub_ms_box=first_pub_box,
                                )
                                total_pub_ms += chunk_pub_ms
                                if not ok:
                                    break
                    if not turn_cancel.is_cancelled and self._is_session_active() and tts_outcome is None:
                        tts_completed = True
                except SpeechTimeoutError as exc:
                    tts_outcome = ReservationOutcome.TIMEOUT
                    tts_err_reason = str(exc)
                    raise
                except asyncio.CancelledError:
                    tts_outcome = ReservationOutcome.CANCELLED
                    raise
                except Exception as exc:
                    tts_err_reason = f"{type(exc).__name__}: {exc}"
                    tts_outcome = (
                        ReservationOutcome.FAILED_BEFORE_DISPATCH
                        if (tts_permit is not None and not tts_permit.dispatched)
                        else ReservationOutcome.AMBIGUOUS
                    )
                    raise
                finally:
                    if tts_permit is not None:
                        if tts_completed:
                            settle_live_permit(
                                tts_permit,
                                outcome=ReservationOutcome.CONFIRMED,
                                connection_outcome="COMPLETED",
                            )
                        else:
                            settle_live_permit(
                                tts_permit,
                                outcome=tts_outcome or (
                                    ReservationOutcome.CANCELLED
                                    if turn_cancel.is_cancelled
                                    else ReservationOutcome.AMBIGUOUS
                                ),
                                connection_outcome="INTERRUPTED_OR_FAILED",
                                rejection_reason=tts_err_reason,
                            )

                if not turn_cancel.is_cancelled and self._is_session_active():
                    complete_ms = (time.monotonic_ns() - turn_t0) / 1_000_000.0
                    tts_total_ms = (time.monotonic_ns() - tts_t0) / 1_000_000.0
                    rss_mb = psutil.Process().memory_info().rss / (1024.0 * 1024.0)
                    _, tx_hash, _ = redact_transcript_for_telemetry(user_text)
                    stt_mode = resolve_engine_transport_mode(self.stt)
                    tts_mode = resolve_engine_transport_mode(self.tts)
                    llm_mode = resolve_llm_transport_mode(self.model_manager, self.model_id)
                    agg_mode = aggregate_transport_mode(stt_mode, tts_mode, llm_mode)
                    is_mock = (
                        self.tts.capabilities().is_mock
                        or self.stt.capabilities().is_mock
                        or agg_mode == TransportMode.MOCK
                    )

                    timing = StageTimingBreakdown(
                        audio_frame_processing_ms=round(self._last_frame_ingest_ms, 3),
                        stt_delivery_ms=round(stt_delivery_ms, 3),
                        llm_ttft_ms=round(llm_ttft_ms, 3),
                        tts_first_chunk_ms=round(tts_ttfa_ms, 3) if tts_ttfa_ms is not None else None,
                        livekit_publish_ms=round(total_pub_ms, 3),
                        complete_turn_ms=round(complete_ms, 3),
                        queue_depth=self.pipeline.output_queue.qsize(),
                        memory_mb=round(rss_mb, 2),
                        is_mock=is_mock,
                        utterance_id=utterance_id,
                        transport_mode=agg_mode,
                        stt_transport_mode=stt_mode,
                        tts_transport_mode=tts_mode,
                        llm_transport_mode=llm_mode,
                        first_livekit_pub_ms=round(first_pub_box[0], 3) if first_pub_box[0] is not None else None,
                    )
                    self.turn_timings.append(timing)

                    metrics = SpeechUsageMetrics(
                        tenant_id=self.context.tenant_id,
                        agent_id=self.context.agent_id,
                        session_id=self.context.session_id,
                        correlation_id=self.context.correlation_id,
                        operation=EngineOperation.STREAMING_TTS,
                        engine_id=self.spec.tts_engine_id,
                        model_id=self.tts.capabilities().provider_name,
                        is_mock=is_mock,
                        transport_mode=agg_mode,
                        ttfa_ms=tts_ttfa_ms,
                        stt_latency_ms=stt_delivery_ms,
                        llm_ttft_ms=llm_ttft_ms,
                        tts_latency_ms=tts_total_ms,
                        end_to_end_turn_ms=complete_ms,
                        rtf=last_rtf,
                        cancellation_latency_ms=turn_cancel.cancellation_latency_ms(),
                        queue_depth=self.pipeline.output_queue.qsize(),
                        memory_mb=round(rss_mb, 2),
                        redacted_transcript_hash=tx_hash,
                    )
                    self.observability.record(metrics)
                    self.metrics_exporter.record_usage_metrics(metrics)
            except asyncio.CancelledError:
                pass
            except SpeechTimeoutError:
                self.metrics_exporter.record_error(
                    provider=self.spec.tts_engine_id,
                    operation="streaming_tts",
                    result="timeout",
                )
            except SpeechSessionOwnershipError:
                await self.shutdown(reason="OWNERSHIP_LOST")
            except Exception as exc:
                self.metrics_exporter.record_error(
                    provider=self.spec.tts_engine_id,
                    operation="streaming_tts",
                    result="provider_error",
                )
                self.cleanup_errors.append(f"turn:{type(exc).__name__}")
            finally:
                if self._active_turn_cancel is turn_cancel:
                    self._active_turn_cancel = None
                    self._active_utterance_id = None
                self._turns_finished_count += 1
                self._last_turn_completed_evt.set()

    async def _execute_streaming_voice_turn(self, *, user_text: str, stt_delivery_ms: float) -> None:
        """
        Phase 3C.4D Step 2A incremental LLM -> ClauseSpeechChunker -> TTS -> LiveKit turn path.
        Uses `VoiceStreamingTurnAdapter(self.guarded_runtime)` exclusively (never bypassing
        GuardedOpenRouterRuntime or ModelManager governance).
        """
        from src.voice_engine.voice_model_qualification import VoiceStreamingTurnAdapter

        async with self._turn_lock:
            if not self._is_session_active():
                self._last_turn_completed_evt.set()
                return
            if self.guarded_runtime is None:
                raise SpeechUnauthorizedError("GuardedOpenRouterRuntime required for streaming voice turns.")
            if self.spec.strict_mode and (not self.model_id or not self.credential_mode):
                raise SpeechUnauthorizedError("Explicit model_id and credential_mode are required.")

            turn_t0 = time.monotonic_ns()
            utterance_id = f"utt-{uuid.uuid4().hex[:10]}"
            turn_cancel = CancellationContext(
                correlation_id=f"{self.spec.correlation_id}-{utterance_id}",
                parent=self.pipeline.root_cancellation,
            )
            self._active_turn_cancel = turn_cancel
            self._active_utterance_id = utterance_id

            clause_queue: asyncio.Queue[Optional[ClauseChunk]] = asyncio.Queue(
                maxsize=max(1, self.spec.max_clause_queue_size)
            )
            chunker = ClauseSpeechChunker(self.spec.clause_chunker_config)
            streaming_adapter = VoiceStreamingTurnAdapter(self.guarded_runtime)

            first_delta_ms: Optional[float] = None
            first_clause_ms: Optional[float] = None
            clauses_count = 0
            llm_metrics_box: List[Any] = []
            producer_error_box: List[Exception] = []
            tts_t0_box: List[Optional[int]] = [None]
            tts_ttfa_box: List[Optional[float]] = [None]
            last_rtf_box: List[Optional[float]] = [None]
            first_pub_box: List[Optional[float]] = [None]
            total_pub_ms_box: List[float] = [0.0]
            tts_session_mode_box: List[str] = ["SINGLE_SESSION_INCREMENTAL"]

            async def _push_clauses(ready: List[ClauseChunk]) -> None:
                nonlocal first_clause_ms, clauses_count
                for clause in ready:
                    if turn_cancel.is_cancelled or not self._is_session_active():
                        return
                    if first_clause_ms is None:
                        first_clause_ms = (time.monotonic_ns() - turn_t0) / 1_000_000.0
                    clauses_count += 1
                    self.emitted_clauses.append(clause)
                    await clause_queue.put(clause)

            async def _enqueue_terminal_sentinel() -> None:
                while clause_queue.full():
                    try:
                        clause_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                try:
                    clause_queue.put_nowait(None)
                except asyncio.QueueFull:
                    await clause_queue.put(None)

            async def _staleness_flusher() -> None:
                poll_sec = min(0.05, max(0.005, chunker.config.max_wait_ms / 4000.0))
                while not turn_cancel.is_cancelled and self._is_session_active():
                    await asyncio.sleep(poll_sec)
                    if turn_cancel.is_cancelled:
                        break
                    stale = chunker.flush_if_stale()
                    if stale:
                        await _push_clauses(stale)

            async def _llm_producer() -> None:
                nonlocal first_delta_ms
                req_id = f"vstream-{uuid.uuid4().hex[:12]}"
                req = ChatRequest(
                    messages=[
                        {"role": "system", "content": self.system_prompt},
                        {"role": "user", "content": user_text},
                    ],
                    model_id=self.model_id or "",
                    tenant_id=self.context.tenant_id,
                    agent_id=self.context.agent_id,
                    credential_mode=self.credential_mode,
                    request_id=req_id,
                    max_tokens=self.spec.llm_max_tokens,
                    is_voice=True,
                )
                llm_mode_arg = self.spec.llm_transport_mode_override or resolve_llm_transport_mode(
                    self.model_manager, self.model_id
                )

                async def _on_delta(delta_ev: Any) -> None:
                    nonlocal first_delta_ms
                    if first_delta_ms is None:
                        first_delta_ms = delta_ev.elapsed_since_dispatch_ms
                    if turn_cancel.is_cancelled:
                        chunker.cancel("turn_cancelled_delta")
                        return
                    ready = chunker.feed(delta_ev.text_delta)
                    if ready:
                        await _push_clauses(ready)

                stale_task = asyncio.create_task(_staleness_flusher())
                try:
                    m = await streaming_adapter.stream_turn(
                        req,
                        cancel_ctx=turn_cancel,
                        transport_mode=llm_mode_arg,
                        on_spoken_delta=_on_delta,
                    )
                    llm_metrics_box.append(m)
                    if m.settlement is not None:
                        self.streaming_settlements.append(m.settlement)
                    if m.preserved_tool_calls:
                        self.requested_tool_calls.extend(m.preserved_tool_calls)
                    if m.error_message and not turn_cancel.is_cancelled:
                        producer_error_box.append(SpeechProviderFailureError(m.error_message))

                    if turn_cancel.is_cancelled or not self._is_session_active():
                        chunker.cancel("turn_cancelled")
                    else:
                        tail = chunker.finish()
                        if tail:
                            await _push_clauses(tail)
                except asyncio.CancelledError:
                    chunker.cancel("task_cancelled")
                    raise
                except Exception as exc:
                    chunker.cancel(f"llm_error:{type(exc).__name__}")
                    producer_error_box.append(exc)
                finally:
                    stale_task.cancel()
                    try:
                        await stale_task
                    except (asyncio.CancelledError, Exception):
                        pass
                    await _enqueue_terminal_sentinel()

            async def _drain_clause_to_tts_session(
                tts_session: IncrementalTTSSession,
                first_clause: ClauseChunk,
            ) -> None:
                await tts_session.send_text(first_clause.text)
                while not turn_cancel.is_cancelled and self._is_session_active():
                    nxt = await clause_queue.get()
                    if nxt is None:
                        break
                    await tts_session.send_text(nxt.text)
                if not turn_cancel.is_cancelled and self._is_session_active():
                    await tts_session.end_input()
                else:
                    await tts_session.cancel("turn_cancelled")

            async def _tts_consumer(utterance_epoch: int) -> None:
                first_clause = await clause_queue.get()
                if first_clause is None or turn_cancel.is_cancelled or not self._is_session_active():
                    return

                tts_t0_box[0] = time.monotonic_ns()
                base_req = SpeechGenerationRequest(
                    tenant_id=self.context.tenant_id,
                    agent_id=self.context.agent_id,
                    session_id=self.context.session_id,
                    correlation_id=self.context.correlation_id,
                    utterance_id=utterance_id,
                    text=first_clause.text,
                    engine_id=self.spec.tts_engine_id,
                    voice_id=self.spec.tts_voice_id,
                    target_sample_rate=self.spec.output_sample_rate,
                    is_cloned_voice=self.spec.is_cloned_voice,
                    consent_record_id=self.spec.consent_record_id,
                    timeout_ms=self.spec.tts_timeout_ms,
                    allow_fallback=False,
                    fencing_generation=self.spec.fencing_generation,
                )

                if hasattr(self.tts, "open_incremental_session"):
                    tts_session_mode_box[0] = "SINGLE_SESSION_INCREMENTAL"
                    tts_permit = self._issue_tts_turn_permit("tts_incremental_session")
                    tts_session = None
                    feeder_task = None
                    tts_completed = False
                    tts_outcome: Optional[ReservationOutcome] = None
                    tts_err_reason: Optional[str] = None
                    try:
                        with bind_live_connection_permit(tts_permit):
                            with bind_cartesia_session_tracker(self._cartesia_credit_tracker):
                                tts_session = await self.tts.open_incremental_session(base_req, self.context, turn_cancel)  # type: ignore[attr-defined]
                        feeder_task = asyncio.create_task(_drain_clause_to_tts_session(tts_session, first_clause))
                        async for chunk in tts_session.receive_chunks():
                            if turn_cancel.is_cancelled or not self._is_session_active():
                                await tts_session.cancel("barge_in")
                                tts_outcome = ReservationOutcome.CANCELLED
                                break
                            if not self._check_ownership_generation(self.spec.fencing_generation):
                                self.publication_gate.begin_fence(reason="OWNERSHIP_LOST")
                                raise SpeechSessionOwnershipError("Ownership lost during incremental TTS.")
                            if chunk.ttfa_ms is not None and tts_ttfa_box[0] is None:
                                tts_ttfa_box[0] = chunk.ttfa_ms
                            if chunk.rtf is not None:
                                last_rtf_box[0] = chunk.rtf
                            ok, pub_ms = await self._publish_tts_chunk(
                                chunk,
                                utterance_id=utterance_id,
                                utterance_epoch=utterance_epoch,
                                turn_cancel=turn_cancel,
                                turn_t0=turn_t0,
                                first_pub_ms_box=first_pub_box,
                            )
                            total_pub_ms_box[0] += pub_ms
                            if not ok:
                                break
                        if not turn_cancel.is_cancelled and self._is_session_active() and tts_outcome is None:
                            tts_completed = True
                    except SpeechTimeoutError as exc:
                        tts_outcome = ReservationOutcome.TIMEOUT
                        tts_err_reason = str(exc)
                        raise
                    except asyncio.CancelledError:
                        tts_outcome = ReservationOutcome.CANCELLED
                        raise
                    except Exception as exc:
                        tts_err_reason = f"{type(exc).__name__}: {exc}"
                        tts_outcome = (
                            ReservationOutcome.FAILED_BEFORE_DISPATCH
                            if (tts_permit is not None and not tts_permit.dispatched)
                            else ReservationOutcome.AMBIGUOUS
                        )
                        raise
                    finally:
                        if feeder_task is not None:
                            if not feeder_task.done():
                                feeder_task.cancel()
                            try:
                                await asyncio.wait_for(feeder_task, timeout=self.spec.shutdown_timeout_sec)
                            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                                pass
                        if tts_session is not None:
                            await tts_session.close()
                        if tts_permit is not None:
                            if tts_completed:
                                settle_live_permit(
                                    tts_permit,
                                    outcome=ReservationOutcome.CONFIRMED,
                                    connection_outcome="COMPLETED",
                                )
                            else:
                                settle_live_permit(
                                    tts_permit,
                                    outcome=tts_outcome or (
                                        ReservationOutcome.CANCELLED
                                        if turn_cancel.is_cancelled
                                        else ReservationOutcome.AMBIGUOUS
                                    ),
                                    connection_outcome="INTERRUPTED_OR_FAILED",
                                    rejection_reason=tts_err_reason,
                                )
                else:
                    tts_session_mode_box[0] = "CLAUSE_SCOPED_SYNTHESIZE_STREAM"
                    pending_clauses: Optional[ClauseChunk] = first_clause
                    while pending_clauses is not None:
                        if turn_cancel.is_cancelled or not self._is_session_active():
                            break
                        c_req = SpeechGenerationRequest(
                            tenant_id=self.context.tenant_id,
                            agent_id=self.context.agent_id,
                            session_id=self.context.session_id,
                            correlation_id=self.context.correlation_id,
                            utterance_id=f"{utterance_id}",
                            text=pending_clauses.text,
                            engine_id=self.spec.tts_engine_id,
                            voice_id=self.spec.tts_voice_id,
                            target_sample_rate=self.spec.output_sample_rate,
                            is_cloned_voice=self.spec.is_cloned_voice,
                            consent_record_id=self.spec.consent_record_id,
                            timeout_ms=self.spec.tts_timeout_ms,
                            allow_fallback=False,
                            fencing_generation=self.spec.fencing_generation,
                        )
                        clause_permit = self._issue_tts_turn_permit("tts_stream")
                        clause_completed = False
                        clause_outcome: Optional[ReservationOutcome] = None
                        clause_err: Optional[str] = None
                        try:
                            with bind_live_connection_permit(clause_permit):
                                async for chunk in self.tts.synthesize_stream(c_req, self.context, turn_cancel):
                                    if turn_cancel.is_cancelled or not self._is_session_active():
                                        clause_outcome = ReservationOutcome.CANCELLED
                                        break
                                    if not self._check_ownership_generation(self.spec.fencing_generation):
                                        self.publication_gate.begin_fence(reason="OWNERSHIP_LOST")
                                        raise SpeechSessionOwnershipError("Ownership lost during clause TTS.")
                                    if chunk.ttfa_ms is not None and tts_ttfa_box[0] is None:
                                        tts_ttfa_box[0] = chunk.ttfa_ms
                                    if chunk.rtf is not None:
                                        last_rtf_box[0] = chunk.rtf
                                    ok, pub_ms = await self._publish_tts_chunk(
                                        chunk,
                                        utterance_id=utterance_id,
                                        utterance_epoch=utterance_epoch,
                                        turn_cancel=turn_cancel,
                                        turn_t0=turn_t0,
                                        first_pub_ms_box=first_pub_box,
                                    )
                                    total_pub_ms_box[0] += pub_ms
                                    if not ok:
                                        return
                            if not turn_cancel.is_cancelled and self._is_session_active() and clause_outcome is None:
                                clause_completed = True
                        except SpeechTimeoutError as exc:
                            clause_outcome = ReservationOutcome.TIMEOUT
                            clause_err = str(exc)
                            raise
                        except asyncio.CancelledError:
                            clause_outcome = ReservationOutcome.CANCELLED
                            raise
                        except Exception as exc:
                            clause_err = f"{type(exc).__name__}: {exc}"
                            clause_outcome = (
                                ReservationOutcome.FAILED_BEFORE_DISPATCH
                                if (clause_permit is not None and not clause_permit.dispatched)
                                else ReservationOutcome.AMBIGUOUS
                            )
                            raise
                        finally:
                            if clause_permit is not None:
                                if clause_completed:
                                    settle_live_permit(
                                        clause_permit,
                                        outcome=ReservationOutcome.CONFIRMED,
                                        connection_outcome="COMPLETED",
                                    )
                                else:
                                    settle_live_permit(
                                        clause_permit,
                                        outcome=clause_outcome or (
                                            ReservationOutcome.CANCELLED
                                            if turn_cancel.is_cancelled
                                            else ReservationOutcome.AMBIGUOUS
                                        ),
                                        connection_outcome="INTERRUPTED_OR_FAILED",
                                        rejection_reason=clause_err,
                                    )
                        pending_clauses = await clause_queue.get()

            try:
                self._assert_ownership_or_close()
                if self.spec.is_cloned_voice:
                    self.consent_repo.assert_valid(
                        tenant_id=self.context.tenant_id,
                        consent_record_id=self.spec.consent_record_id,
                        voice_id=self.spec.tts_voice_id,
                    )

                self.pipeline.begin_utterance(utterance_id)
                utterance_epoch = self.bridge.activate_utterance(utterance_id)

                producer_task = asyncio.create_task(_llm_producer())
                consumer_task = asyncio.create_task(_tts_consumer(utterance_epoch))
                try:
                    await asyncio.gather(producer_task, consumer_task)
                finally:
                    for t in (producer_task, consumer_task):
                        if not t.done():
                            t.cancel()
                            try:
                                await asyncio.wait_for(t, timeout=self.spec.shutdown_timeout_sec)
                            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                                pass

                if producer_error_box and not turn_cancel.is_cancelled:
                    raise producer_error_box[0]

                if not turn_cancel.is_cancelled and self._is_session_active() and clauses_count > 0:
                    complete_ms = (time.monotonic_ns() - turn_t0) / 1_000_000.0
                    tts_total_ms = (
                        (time.monotonic_ns() - tts_t0_box[0]) / 1_000_000.0
                        if tts_t0_box[0] is not None
                        else 0.0
                    )
                    rss_mb = psutil.Process().memory_info().rss / (1024.0 * 1024.0)
                    _, tx_hash, _ = redact_transcript_for_telemetry(user_text)
                    stt_mode = resolve_engine_transport_mode(self.stt)
                    tts_mode = resolve_engine_transport_mode(self.tts)
                    llm_mode = self.spec.llm_transport_mode_override or resolve_llm_transport_mode(
                        self.model_manager, self.model_id
                    )
                    agg_mode = aggregate_transport_mode(stt_mode, tts_mode, llm_mode)
                    is_mock = (
                        self.tts.capabilities().is_mock
                        or self.stt.capabilities().is_mock
                        or agg_mode == TransportMode.MOCK
                    )

                    llm_m = llm_metrics_box[0] if llm_metrics_box else None
                    stl_status = (
                        llm_m.settlement.status.value
                        if (llm_m is not None and llm_m.settlement is not None)
                        else None
                    )
                    tool_ids = (
                        tuple(tc.id for tc in llm_m.preserved_tool_calls if getattr(tc, "id", None))
                        if llm_m is not None
                        else ()
                    )
                    effective_ttft = first_delta_ms if first_delta_ms is not None else complete_ms
                    c_stats = chunker.stats()

                    timing = StageTimingBreakdown(
                        audio_frame_processing_ms=round(self._last_frame_ingest_ms, 3),
                        stt_delivery_ms=round(stt_delivery_ms, 3),
                        llm_ttft_ms=round(effective_ttft, 3),
                        tts_first_chunk_ms=round(tts_ttfa_box[0], 3) if tts_ttfa_box[0] is not None else None,
                        livekit_publish_ms=round(total_pub_ms_box[0], 3),
                        complete_turn_ms=round(complete_ms, 3),
                        queue_depth=self.pipeline.output_queue.qsize(),
                        memory_mb=round(rss_mb, 2),
                        is_mock=is_mock,
                        utterance_id=utterance_id,
                        transport_mode=agg_mode,
                        stt_transport_mode=stt_mode,
                        tts_transport_mode=tts_mode,
                        llm_transport_mode=llm_mode,
                        streaming_llm_used=True,
                        first_llm_delta_ms=round(first_delta_ms, 3) if first_delta_ms is not None else None,
                        first_clause_emitted_ms=round(first_clause_ms, 3) if first_clause_ms is not None else None,
                        first_livekit_pub_ms=round(first_pub_box[0], 3) if first_pub_box[0] is not None else None,
                        clauses_emitted=clauses_count,
                        discarded_chars_on_cancel=c_stats.discarded_chars,
                        tts_session_mode=tts_session_mode_box[0],
                        llm_settlement_status=stl_status,
                        requested_tool_call_ids=tool_ids,
                    )
                    self.turn_timings.append(timing)

                    metrics = SpeechUsageMetrics(
                        tenant_id=self.context.tenant_id,
                        agent_id=self.context.agent_id,
                        session_id=self.context.session_id,
                        correlation_id=self.context.correlation_id,
                        operation=EngineOperation.STREAMING_TTS,
                        engine_id=self.spec.tts_engine_id,
                        model_id=self.tts.capabilities().provider_name,
                        is_mock=is_mock,
                        transport_mode=agg_mode,
                        ttfa_ms=tts_ttfa_box[0],
                        stt_latency_ms=stt_delivery_ms,
                        llm_ttft_ms=effective_ttft,
                        tts_latency_ms=tts_total_ms,
                        end_to_end_turn_ms=complete_ms,
                        rtf=last_rtf_box[0],
                        cancellation_latency_ms=turn_cancel.cancellation_latency_ms(),
                        queue_depth=self.pipeline.output_queue.qsize(),
                        memory_mb=round(rss_mb, 2),
                        redacted_transcript_hash=tx_hash,
                    )
                    self.observability.record(metrics)
                    self.metrics_exporter.record_usage_metrics(metrics)
            except asyncio.CancelledError:
                chunker.cancel("asyncio_cancelled")
            except SpeechTimeoutError:
                chunker.cancel("timeout")
                self.metrics_exporter.record_error(
                    provider=self.spec.tts_engine_id,
                    operation="streaming_tts",
                    result="timeout",
                )
            except SpeechSessionOwnershipError:
                chunker.cancel("ownership_lost")
                await self.shutdown(reason="OWNERSHIP_LOST")
            except Exception as exc:
                chunker.cancel(f"turn_error:{type(exc).__name__}")
                self.metrics_exporter.record_error(
                    provider=self.spec.tts_engine_id,
                    operation="streaming_tts",
                    result="provider_error",
                )
                self.cleanup_errors.append(f"streaming_turn:{type(exc).__name__}")
            finally:
                if self._active_turn_cancel is turn_cancel:
                    self._active_turn_cancel = None
                    self._active_utterance_id = None
                self._turns_finished_count += 1
                self._last_turn_completed_evt.set()

    async def wait_for_turns(self, timeout_sec: float = 2.0, *, expected_turns: Optional[int] = None) -> None:
        deadline = time.monotonic() + timeout_sec
        if expected_turns is None:
            await asyncio.wait_for(self._last_turn_completed_evt.wait(), timeout=timeout_sec)
            return
        while self._turns_finished_count < expected_turns:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise asyncio.TimeoutError(f"Timed out waiting for {expected_turns} turns.")
            self._last_turn_completed_evt.clear()
            if self._turns_finished_count >= expected_turns:
                return
            await asyncio.wait_for(self._last_turn_completed_evt.wait(), timeout=rem)

    async def shutdown(self, *, reason: str = "WORKER_SHUTDOWN") -> None:
        async with self._close_lock:
            if self._closed:
                return
            self._closed = True
            self._active = False
            self.bridge.invalidate_utterance(self._active_utterance_id)
            self.publication_gate.begin_fence(reason=reason)
            self.audio_source.clear_queue()
            self.pipeline.root_cancellation.cancel(reason=reason, requested_by="worker_shutdown")
            if self._active_turn_cancel is not None:
                self._active_turn_cancel.cancel(reason=reason, requested_by="worker_shutdown")

            current_task = asyncio.current_task()
            for task in (self._active_turn_task, self._stt_loop_task, self._stt_feeder_task):
                if task is not None and not task.done() and task is not current_task:
                    task.cancel()
                    try:
                        await asyncio.wait_for(task, timeout=self.spec.shutdown_timeout_sec)
                    except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                        pass

            for label, coro in (
                ("stt.close_stream", self.stt.close_stream(self.context)),
                ("tts.close", self.tts.close()),
            ):
                try:
                    await asyncio.wait_for(coro, timeout=self.spec.shutdown_timeout_sec)
                except Exception as exc:
                    self.cleanup_errors.append(f"{label}:{type(exc).__name__}")

            try:
                await self.bridge.close(reason=reason, timeout_sec=self.spec.shutdown_timeout_sec)
            except Exception as exc:
                self.cleanup_errors.append(f"bridge.close:{type(exc).__name__}")

            self.session_manager.close_session(
                tenant_id=self.context.tenant_id,
                session_id=self.context.session_id,
                reason=reason,
            )
            if self._stt_permit is not None and not self._stt_permit.settled:
                if self._stt_errored:
                    settle_live_permit(
                        self._stt_permit,
                        outcome=ReservationOutcome.AMBIGUOUS,
                        connection_outcome=f"SHUTDOWN:{reason}",
                    )
                elif self._stt_started_monotonic is not None:
                    elapsed_min = max(0.001, (time.monotonic() - self._stt_started_monotonic) / 60.0)
                    raw_cost = (
                        elapsed_min * DEEPGRAM_NOVA3_MONOLINGUAL_PAYG_USD_PER_MIN
                        if self._provider_base_key(self.stt) == "deepgram"
                        else self._stt_permit.estimated_cost_usd
                    )
                    bounded_actual = round(min(self._stt_permit.estimated_cost_usd, max(1e-6, raw_cost)), 6)
                    settle_live_permit(
                        self._stt_permit,
                        outcome=ReservationOutcome.CONFIRMED,
                        confirmed_cost_usd=bounded_actual,
                        connection_outcome=f"CLOSED:{reason}",
                    )
                else:
                    settle_live_permit(
                        self._stt_permit,
                        outcome=(
                            ReservationOutcome.FAILED_BEFORE_DISPATCH
                            if not self._stt_permit.dispatched
                            else ReservationOutcome.AMBIGUOUS
                        ),
                        connection_outcome=f"SHUTDOWN:{reason}",
                    )
            if self._stt_slot_acquired and self.guardrail_controller is not None:
                self.guardrail_controller.release_session_slot(self.context.session_id)
                self._stt_slot_acquired = False
            self.transcripts.clear()
            self.metrics_exporter.set_session_counts(
                provider=self.spec.tts_engine_id,
                active_sessions=self.session_manager.active_session_count(),
                active_streams=0,
            )


class LiveKitVoiceEngineWorkerHost:
    """
    Additive worker lifecycle coordinator managing concurrent room sessions,
    singleton metrics export, restarts, and provider health reporting.
    """

    def __init__(
        self,
        *,
        config: VoiceEngineConfig,
        registry: SpeechEngineRegistry,
        observability: Optional[VoiceObservabilityCollector] = None,
        metrics_exporter: Optional[VoiceEngineMetricsExporter] = None,
    ) -> None:
        self.config = config
        self.registry = registry
        self.observability = observability or VoiceObservabilityCollector()
        # Singleton prevents duplicate Prometheus collector registration on restarts
        self.metrics_exporter = metrics_exporter or get_voice_engine_metrics_exporter()
        self.session_manager = VoiceSessionManager(config)
        self._sessions: Dict[Tuple[str, str], LiveKitVoiceEngineWorkerSession] = {}
        self.restart_count = 0

    @property
    def active_sessions_count(self) -> int:
        return len(self._sessions)

    async def start_session(
        self,
        *,
        spec: WorkerSessionSpec,
        audio_source: LiveKitAudioSourcePort,
        model_manager: Optional[Any] = None,
        model_repo: Optional[Any] = None,
        telephony_repo: Optional[Any] = None,
        consent_repo: Optional[Any] = None,
        ownership_validator: Optional[Callable[[str, int], bool]] = None,
        frame_builder: Optional[Callable[[bytes, int, int], Any]] = None,
        guarded_runtime: Optional[Any] = None,
        guardrail_controller: Optional[SandboxGuardrailController] = None,
    ) -> LiveKitVoiceEngineWorkerSession:
        session = LiveKitVoiceEngineWorkerSession(
            spec=spec,
            registry=self.registry,
            session_manager=self.session_manager,
            audio_source=audio_source,
            model_manager=model_manager,
            model_repo=model_repo,
            telephony_repo=telephony_repo,
            consent_repo=consent_repo,
            ownership_validator=ownership_validator,
            observability=self.observability,
            metrics_exporter=self.metrics_exporter,
            frame_builder=frame_builder,
            guarded_runtime=guarded_runtime,
            guardrail_controller=guardrail_controller,
        )
        await session.start()
        self._sessions[(spec.tenant_id, spec.session_id)] = session
        return session

    async def close_session(self, *, tenant_id: str, session_id: str, reason: str = "SESSION_ENDED") -> None:
        session = self._sessions.pop((tenant_id, session_id), None)
        if session is not None:
            await session.shutdown(reason=reason)

    async def shutdown_all(self, *, reason: str = "WORKER_SHUTDOWN") -> None:
        active = list(self._sessions.items())
        self._sessions.clear()
        await asyncio.gather(*(sess.shutdown(reason=reason) for _, sess in active), return_exceptions=True)

    async def restart(self) -> None:
        await self.shutdown_all(reason="WORKER_RESTART")
        self.restart_count += 1
        # Keep the singleton metrics exporter cleanly without creating duplicate collectors
        self.metrics_exporter = get_voice_engine_metrics_exporter()
        self.session_manager = VoiceSessionManager(self.config)

    async def health_snapshot(self) -> Dict[str, Any]:
        provider_health: Dict[str, Any] = {}
        for stt_id, stt in self.registry._stt_engines.items():
            h = await stt.health()
            provider_health[stt_id] = {
                "healthy": h.healthy,
                "active_streams": h.active_streams,
                "queue_depth": h.queue_depth,
            }
        for tts_id, tts in self.registry._tts_engines.items():
            h = await tts.health()
            provider_health[tts_id] = {
                "healthy": h.healthy,
                "active_streams": h.active_streams,
                "queue_depth": h.queue_depth,
            }
        return {
            "active_sessions": len(self._sessions),
            "restart_count": self.restart_count,
            "providers": provider_health,
        }
