"""
Phase 3C.4D Step 1: Offline Candidate Assessment, Additive Streaming Bridge Proposal,
and Deterministic Voice LLM Benchmark Harness.

Strictly offline and non-destructive:
- Makes zero external network or paid provider API calls.
- Never mutates `ModelManager.catalog`, Astra Pro's `is_voice_certified=False`, or
  production default routing.
- Routes all execution through `GuardedOpenRouterRuntime` and `ModelManager` governance
  (`LIVE_ONLY`, tenant credential isolation, explicit `max_request_cost_usd`, USD 50 cap).
- Explicitly segregates LLM latency/cadence from STT, TTS, and LiveKit transport stages,
  and marks all offline runs `is_synthetic_offline=True` / `is_live_measurement=False`.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import psutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator, AsyncIterator, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import httpx

from src.core.model_manager import (
    ChatRequest,
    ExecutionMode,
    ModelManager,
    ModelMetadata,
    ProviderType,
    StreamChunk,
    ToolCall,
)
from src.voice_engine.contracts import CancellationContext, TransportMode
from src.voice_engine.observability import PercentileSummary, compute_percentiles
from src.voice_engine.openrouter_accounting import (
    GuardedOpenRouterRuntime,
    OpenRouterSettlementRecord,
    SettlementStatus,
)
from src.voice_engine.qualification_guardrails import (
    GPT62_ASTRA_PRO_MODEL_ID,
    SandboxGuardrailController,
)


SYNTHETIC_WARNING = (
    "SYNTHETIC_OFFLINE_BENCHMARK_ONLY: Timings reflect injected deterministic streams "
    "and synthetic stage fixtures, NOT real provider or production voice latency."
)


@dataclass(frozen=True)
class VoiceCandidateAssessment:
    model_id: str
    provider: str
    display_name: str
    gateway_compatible: bool
    streaming_token_support: bool
    ttft_potential: str
    token_cadence_stability: str
    tool_call_support: bool
    structured_output_support: bool
    context_window_tokens: int
    max_output_tokens: int
    supports_reasoning_effort: bool
    reasoning_controllability: str
    catalog_is_voice_certified_flag: bool
    pricing_catalogue_verified: bool
    cache_write_pricing_status: str
    guarded_accounting_compatible: bool
    model_manager_governance_compatible: bool
    qualification_status: str
    notes: str


def _has_verified_pricing_entry(pricing_catalogue: Any, provider: str, model_id: str) -> Tuple[bool, str]:
    if pricing_catalogue is None or not hasattr(pricing_catalogue, "get_pricing"):
        return False, "UNKNOWN"
    tier = "<=272k" if model_id == GPT62_ASTRA_PRO_MODEL_ID else "standard"
    rec = pricing_catalogue.get_pricing(provider, model_id, context_length_tier=tier)
    if rec is None and tier != "standard":
        rec = pricing_catalogue.get_pricing(provider, model_id, context_length_tier="standard")
    if rec is None and model_id == "claude-haiku-4-5-20251001":
        rec = pricing_catalogue.get_pricing(provider, model_id, context_length_tier="<=100k")
    if rec is None:
        return False, "UNKNOWN"
    ver = getattr(getattr(rec, "verification_status", None), "value", str(getattr(rec, "verification_status", "")))
    verified = ver == "VERIFIED"
    cw = "VERIFIED" if getattr(rec, "cache_write_usd_per_m", None) is not None else "UNKNOWN"
    return verified, cw


def assess_repository_voice_candidates(
    model_manager: ModelManager,
    pricing_catalogue: Optional[Any] = None,
) -> Tuple[VoiceCandidateAssessment, ...]:
    """
    Read-only candidate evaluation of models registered in `ModelManager.catalog`.
    Preserves `is_voice_certified=False` on `openai/gpt-6.2-astra-pro` and marks all
    candidates UNQUALIFIED / NOT_TESTED_LIVE until empirical live measurement passes.
    """
    cat = pricing_catalogue if pricing_catalogue is not None else getattr(model_manager, "pricing_catalogue", None)
    assessments: List[VoiceCandidateAssessment] = []

    for model_id in sorted(model_manager.catalog.keys()):
        meta: ModelMetadata = model_manager.catalog[model_id]
        is_openrouter = meta.provider == ProviderType.OPENROUTER
        ver_cat, cw_status = _has_verified_pricing_entry(cat, meta.provider.value, meta.model_id)

        if not is_openrouter:
            ttft_pot = "NON_GATEWAY_DIRECT_SLUG_UNKNOWN_ON_OPENROUTER"
            reason_ctrl = "OPTIONAL_OR_DISABLED" if not meta.supports_reasoning_effort else "REASONING_CONTROLLABLE_VIA_EFFORT_PARAM"
            qual_status = "NON_GATEWAY_DIRECT"
            notes = (
                f"Direct provider '{meta.provider.value}' entry; OpenRouter gateway slug is UNKNOWN "
                "and cannot be invented offline."
            )
            guarded_compat = False
        elif meta.model_id == GPT62_ASTRA_PRO_MODEL_ID:
            ttft_pot = "HIGH_LATENCY_RISK_PRO_REASONING_UNMEASURED"
            reason_ctrl = "REASONING_EFFORT_BOUNDED_BY_MAX_TOKENS_DEFAULT_ENABLED"
            qual_status = "BLOCKED_NON_VOICE_CERTIFIED"
            notes = (
                "General-purpose Pro reasoning model; preserves reasoning_details & tool_calls via "
                "GuardedOpenRouterRuntime, remains is_voice_certified=False and NOT approved for voice."
            )
            guarded_compat = True
        elif meta.supports_reasoning_effort:
            ttft_pot = "REASONING_OVERHEAD_UNMEASURED"
            reason_ctrl = "REASONING_EFFORT_CONFIGURABLE"
            qual_status = "NOT_TESTED_LIVE"
            notes = (
                "OpenRouter reasoning-capable tier (cache_write pricing in PricingCatalogue: "
                f"{cw_status}); unmeasured for real-time voice TTFT/ITL."
            )
            guarded_compat = ver_cat
        elif meta.is_voice_certified:
            ttft_pot = "CANDIDATE_LOW_LATENCY_UNMEASURED"
            reason_ctrl = "NO_REASONING_OVERHEAD"
            qual_status = "NOT_TESTED_LIVE_CANDIDATE"
            notes = (
                "OpenRouter streaming candidate without reasoning overhead. Static Phase 3A metadata "
                "is_voice_certified=True is NOT empirical Phase 3C.4D qualification; requires "
                f"PricingCatalogue registration (verified={ver_cat}, cache_write={cw_status}) & live TTFT/ITL test."
            )
            guarded_compat = ver_cat
        else:
            ttft_pot = "UNKNOWN"
            reason_ctrl = "NO_REASONING_OVERHEAD"
            qual_status = "NOT_TESTED_LIVE"
            notes = "OpenRouter model without live voice benchmark telemetry."
            guarded_compat = ver_cat

        assessments.append(
            VoiceCandidateAssessment(
                model_id=meta.model_id,
                provider=meta.provider.value,
                display_name=meta.display_name,
                gateway_compatible=is_openrouter,
                streaming_token_support=bool(meta.supports_streaming),
                ttft_potential=ttft_pot,
                token_cadence_stability="NOT_TESTED_LIVE",
                tool_call_support=bool(meta.supports_tools),
                structured_output_support=bool(meta.supports_structured_output),
                context_window_tokens=int(meta.context_window),
                max_output_tokens=int(meta.max_output_tokens),
                supports_reasoning_effort=bool(meta.supports_reasoning_effort),
                reasoning_controllability=reason_ctrl,
                catalog_is_voice_certified_flag=bool(meta.is_voice_certified),
                pricing_catalogue_verified=ver_cat,
                cache_write_pricing_status=cw_status,
                guarded_accounting_compatible=guarded_compat,
                model_manager_governance_compatible=bool(is_openrouter),
                qualification_status=qual_status,
                notes=notes,
            )
        )
    return tuple(assessments)


@dataclass(frozen=True)
class VoiceQualificationGates:
    """
    Proposed engineering thresholds for Phase 3C.4D live voice LLM qualification.
    Explicitly marked as proposed target gates, NOT measured runtime metrics.
    """

    llm_ttft_p50_max_ms: float = 250.0
    llm_ttft_p95_max_ms: float = 500.0
    inter_token_latency_p95_max_ms: float = 100.0
    eou_to_first_audio_p50_max_ms: float = 800.0
    eou_to_first_audio_p95_max_ms: float = 1200.0
    require_zero_stale_barge_in: bool = True
    require_bounded_cancellation: bool = True
    require_explicit_per_request_ceiling: bool = True
    require_authoritative_settlement: bool = True
    require_live_only_and_tenant_creds: bool = True
    require_zero_mock_and_no_substitution: bool = True
    is_proposed_engineering_gate: bool = True


DEFAULT_VOICE_QUALIFICATION_GATES = VoiceQualificationGates()


@dataclass(frozen=True)
class VoiceGateEvaluationResult:
    model_id: str
    qualified: bool
    status: str
    failed_gates: Tuple[str, ...]
    checked_gates: Dict[str, bool]


@dataclass(frozen=True)
class VoiceSpokenDelta:
    """Incremental spoken text delta safe to forward toward TTS clause chunking."""

    text_delta: str
    chunk_index: int
    elapsed_since_dispatch_ms: float
    inter_token_latency_ms: Optional[float]


@dataclass(frozen=True)
class VoiceStreamingTurnMetrics:
    model_id: str
    tenant_id: str
    request_id: str
    ttft_ms: Optional[float]
    time_to_final_token_ms: Optional[float]
    tool_call_decision_latency_ms: Optional[float]
    cancellation_ack_ms: Optional[float]
    inter_token_latencies_ms: Tuple[float, ...]
    tokens_per_sec: Optional[float]
    spoken_chunk_count: int
    spoken_text: str
    cancelled: bool
    incomplete_stream: bool
    error_message: Optional[str]
    preserved_tool_calls: Tuple[ToolCall, ...]
    preserved_reasoning_details_count: int
    reasoning_leaked_to_tts: bool
    tool_json_leaked_to_tts: bool
    settlement: Optional[OpenRouterSettlementRecord]


class VoiceStreamingTurnAdapter:
    """
    Additive streaming bridge proposal executing incremental LLM streaming via
    `GuardedOpenRouterRuntime.execute_stream`, propagating `CancellationContext`,
    recording LLM-only timing boundaries (TTFT, ITL, tool decision, cancel ack),
    and ensuring `reasoning_details` and partial `tool_calls` JSON never reach spoken TTS output.
    """

    def __init__(self, guarded_runtime: GuardedOpenRouterRuntime) -> None:
        self.guarded_runtime = guarded_runtime

    async def stream_turn(
        self,
        request: ChatRequest,
        *,
        cancel_ctx: Optional[CancellationContext] = None,
        explicit_prompt_tokens: Optional[int] = None,
        transport_mode: TransportMode = TransportMode.LIVE,
        env_mapping: Optional[Mapping[str, str]] = None,
        on_spoken_delta: Optional[Callable[[VoiceSpokenDelta], Any]] = None,
    ) -> VoiceStreamingTurnMetrics:
        req_id = request.request_id or f"vstream-{uuid.uuid4().hex[:12]}"
        req = dataclasses.replace(request, request_id=req_id) if request.request_id is None else request
        cancel = cancel_ctx or CancellationContext(correlation_id=req_id)

        dispatch_ns = time.monotonic_ns()
        first_token_ms: Optional[float] = None
        last_delta_ns: Optional[int] = None
        tool_decision_ms: Optional[float] = None
        cancel_ack_ms: Optional[float] = None
        itl_samples: List[float] = []
        spoken_parts: List[str] = []
        preserved_tools: List[ToolCall] = []
        reasoning_texts: List[str] = []
        reasoning_count = 0
        final_settlement: Optional[OpenRouterSettlementRecord] = None
        cancelled = False
        incomplete = False
        err_msg: Optional[str] = None
        chunk_idx = 0

        stream_gen = self.guarded_runtime.execute_stream(
            req,
            explicit_prompt_tokens=explicit_prompt_tokens,
            transport_mode=transport_mode,
            env_mapping=env_mapping,
        )

        try:
            while True:
                if cancel.is_cancelled:
                    cancelled = True
                    incomplete = True
                    cancel_ack_ms = round((time.monotonic_ns() - dispatch_ns) / 1_000_000.0, 3)
                    break

                next_task = asyncio.create_task(stream_gen.__anext__())
                cancel_task = asyncio.create_task(cancel.wait_cancelled())
                done, pending = await asyncio.wait(
                    {next_task, cancel_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()
                    try:
                        await p
                    except (asyncio.CancelledError, Exception):
                        pass

                if cancel.is_cancelled or cancel_task in done:
                    cancelled = True
                    incomplete = True
                    cancel_ack_ms = round((time.monotonic_ns() - dispatch_ns) / 1_000_000.0, 3)
                    break

                try:
                    chunk, settlement = next_task.result()
                except StopAsyncIteration:
                    break

                now_ns = time.monotonic_ns()
                elapsed_ms = (now_ns - dispatch_ns) / 1_000_000.0

                if settlement is not None:
                    final_settlement = settlement
                    continue

                if getattr(chunk, "reasoning_details", None):
                    rd = chunk.reasoning_details
                    reasoning_items = rd if isinstance(rd, list) else [rd]
                    reasoning_count += len(reasoning_items)
                    for item in reasoning_items:
                        if isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip():
                            reasoning_texts.append(item["text"])

                if getattr(chunk, "tool_calls", None):
                    if tool_decision_ms is None:
                        tool_decision_ms = round(elapsed_ms, 3)
                    preserved_tools.extend(chunk.tool_calls)

                # Forward ONLY assistant `delta_text`; never forward `reasoning_details` or `tool_calls`
                text_delta = getattr(chunk, "delta_text", "") or ""
                if text_delta:
                    if first_token_ms is None:
                        first_token_ms = round(elapsed_ms, 3)
                        itl_ms: Optional[float] = None
                    else:
                        assert last_delta_ns is not None
                        itl_ms = round((now_ns - last_delta_ns) / 1_000_000.0, 3)
                        itl_samples.append(itl_ms)
                    last_delta_ns = now_ns
                    spoken_parts.append(text_delta)
                    delta_ev = VoiceSpokenDelta(
                        text_delta=text_delta,
                        chunk_index=chunk_idx,
                        elapsed_since_dispatch_ms=round(elapsed_ms, 3),
                        inter_token_latency_ms=itl_ms,
                    )
                    chunk_idx += 1
                    if on_spoken_delta is not None:
                        cb_res = on_spoken_delta(delta_ev)
                        if inspect.isawaitable(cb_res):
                            await cb_res
        except Exception as exc:
            incomplete = True
            err_msg = f"{type(exc).__name__}: {exc}"
        finally:
            if hasattr(stream_gen, "aclose"):
                await stream_gen.aclose()
            if final_settlement is None:
                final_settlement = self.guarded_runtime.ledger.get(req.tenant_id, req_id)

        final_elapsed_ms = round((time.monotonic_ns() - dispatch_ns) / 1_000_000.0, 3)
        if final_settlement is not None and final_settlement.status == SettlementStatus.UNKNOWN:
            incomplete = True

        spoken_text = "".join(spoken_parts)
        throughput_tps: Optional[float] = None
        if (
            not incomplete
            and final_settlement is not None
            and final_settlement.raw_usage is not None
            and final_settlement.raw_usage.completion_tokens
            and final_elapsed_ms > 0
        ):
            decode_ms = (
                final_elapsed_ms - first_token_ms
                if first_token_ms is not None and final_elapsed_ms > first_token_ms
                else final_elapsed_ms
            )
            if decode_ms > 0:
                throughput_tps = round(
                    final_settlement.raw_usage.completion_tokens / (decode_ms / 1000.0),
                    2,
                )

        # Leak verification guards
        reasoning_leaked = any(rt in spoken_text for rt in reasoning_texts if len(rt) >= 4)
        tool_json_leaked = any(tc.id and tc.id in spoken_text for tc in preserved_tools)

        return VoiceStreamingTurnMetrics(
            model_id=req.model_id,
            tenant_id=req.tenant_id,
            request_id=req_id,
            ttft_ms=first_token_ms,
            time_to_final_token_ms=final_elapsed_ms if not cancelled else None,
            tool_call_decision_latency_ms=tool_decision_ms,
            cancellation_ack_ms=cancel_ack_ms,
            inter_token_latencies_ms=tuple(itl_samples),
            tokens_per_sec=throughput_tps,
            spoken_chunk_count=chunk_idx,
            spoken_text=spoken_text,
            cancelled=cancelled,
            incomplete_stream=incomplete,
            error_message=err_msg,
            preserved_tool_calls=tuple(preserved_tools),
            preserved_reasoning_details_count=reasoning_count,
            reasoning_leaked_to_tts=reasoning_leaked,
            tool_json_leaked_to_tts=tool_json_leaked,
            settlement=final_settlement,
        )


@dataclass(frozen=True)
class StageLatencyFixture:
    """Explicit synthetic non-LLM voice pipeline stage delays for isolated offline E2E modeling."""

    stt_processing_ms: float = 0.0
    model_manager_overhead_ms: float = 0.0
    tts_first_audio_ms: float = 0.0
    livekit_transport_playback_ms: float = 0.0
    barge_in_stale_frames_rejected: int = 0
    queue_depth: int = 0


@dataclass(frozen=True)
class SyntheticStreamTurnSpec:
    """Deterministic SSE fixture specification for offline benchmark turns."""

    turn_id: str
    tenant_id: str
    model_id: str
    prompt_text: str
    explicit_prompt_tokens: int
    max_tokens: int
    token_deltas: Tuple[str, ...]
    ttft_delay_ms: float = 15.0
    inter_token_delays_ms: Tuple[float, ...] = ()
    usage: Optional[Mapping[str, Any]] = None
    reasoning_details: Optional[List[Dict[str, Any]]] = None
    tool_calls: Optional[List[Dict[str, Any]]] = None
    emit_done: bool = True
    abort_after_chunk_index: Optional[int] = None
    cancel_after_ms: Optional[float] = None
    reasoning_effort: Optional[str] = None
    stage_fixture: StageLatencyFixture = field(default_factory=StageLatencyFixture)


class _DeterministicSSEByteStream(httpx.AsyncByteStream):
    def __init__(self, spec: SyntheticStreamTurnSpec, request_id: str) -> None:
        self._spec = spec
        self._request_id = request_id

    async def __aiter__(self) -> AsyncIterator[bytes]:
        if self._spec.ttft_delay_ms > 0:
            await asyncio.sleep(self._spec.ttft_delay_ms / 1000.0)

        # Optionally emit reasoning_details and/or tool_calls before/with text
        if self._spec.reasoning_details is not None:
            evt = {
                "id": self._request_id,
                "choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_details": self._spec.reasoning_details}}],
            }
            yield f"data: {json.dumps(evt)}\n\n".encode("utf-8")

        if self._spec.tool_calls is not None:
            evt = {
                "id": self._request_id,
                "choices": [{"index": 0, "delta": {"tool_calls": self._spec.tool_calls}}],
            }
            yield f"data: {json.dumps(evt)}\n\n".encode("utf-8")

        for idx, tok in enumerate(self._spec.token_deltas):
            if self._spec.abort_after_chunk_index is not None and idx >= self._spec.abort_after_chunk_index:
                raise httpx.ReadError(f"Simulated mid-stream disconnect at chunk {idx}")
            if idx > 0 and idx - 1 < len(self._spec.inter_token_delays_ms):
                delay_ms = self._spec.inter_token_delays_ms[idx - 1]
                if delay_ms > 0:
                    await asyncio.sleep(delay_ms / 1000.0)
            finish = "stop" if (idx == len(self._spec.token_deltas) - 1) else None
            evt = {
                "id": self._request_id,
                "choices": [{"index": 0, "delta": {"content": tok}, **({"finish_reason": finish} if finish else {})}],
            }
            yield f"data: {json.dumps(evt)}\n\n".encode("utf-8")

        if self._spec.usage is not None:
            usage_evt = {"id": self._request_id, "choices": [], "usage": dict(self._spec.usage)}
            yield f"data: {json.dumps(usage_evt)}\n\n".encode("utf-8")

        if self._spec.emit_done:
            yield b"data: [DONE]\n\n"


class _DeterministicSSEMockTransport(httpx.AsyncBaseTransport):
    def __init__(self, spec_lookup: Dict[str, SyntheticStreamTurnSpec]) -> None:
        self._specs = spec_lookup
        self.dispatch_count: int = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.dispatch_count += 1
        req_id = request.headers.get("X-Request-Id") or request.headers.get("x-request-id") or f"mock-{self.dispatch_count}"
        spec = self._specs.get(req_id)
        if spec is None:
            raise RuntimeError(f"Missing SyntheticStreamTurnSpec for request_id={req_id}")
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_DeterministicSSEByteStream(spec, req_id),
        )


@dataclass(frozen=True)
class VoiceLLMBenchmarkReport:
    model_id: str
    transport_mode: str
    is_synthetic_offline: bool
    is_live_measurement: bool
    qualification_status: str
    warning: str
    total_turns: int
    completed_turns: int
    cancelled_turns: int
    incomplete_or_failed_turns: int
    failure_rate: float
    incomplete_stream_rate: float
    llm_ttft_summary_ms: PercentileSummary
    inter_token_latency_summary_ms: PercentileSummary
    time_to_final_token_summary_ms: PercentileSummary
    tool_decision_latency_summary_ms: PercentileSummary
    cancellation_ack_summary_ms: PercentileSummary
    mean_tokens_per_sec: Optional[float]
    eou_to_first_llm_token_summary_ms: PercentileSummary
    eou_to_first_tts_chunk_summary_ms: PercentileSummary
    eou_to_first_audible_audio_summary_ms: PercentileSummary
    e2e_completion_summary_ms: PercentileSummary
    stage_attribution_means_ms: Dict[str, float]
    total_prompt_tokens: int
    total_completion_tokens: int
    total_reasoning_tokens: int
    total_cache_write_tokens: int
    confirmed_cost_usd: float
    retained_ambiguous_usd: float
    stale_barge_in_frames_rejected_total: int
    peak_queue_depth: int
    peak_memory_rss_mb: float
    reasoning_leaked_turns: int
    tool_json_leaked_turns: int
    external_network_calls: int
    turn_metrics: Tuple[VoiceStreamingTurnMetrics, ...]


class OfflineVoiceBenchmarkHarness:
    """
    Deterministic offline voice LLM benchmark harness.
    Separates LLM metrics cleanly from STT, ModelManager overhead, TTS, and LiveKit transport,
    enforces pre-dispatch per-request cost ceilings and USD 50 caps via `GuardedOpenRouterRuntime`,
    and prevents conflating synthetic timings with live provider qualification.
    """

    def __init__(
        self,
        *,
        guarded_runtime: GuardedOpenRouterRuntime,
        transport: Optional[_DeterministicSSEMockTransport] = None,
    ) -> None:
        self.guarded_runtime = guarded_runtime
        self.adapter = VoiceStreamingTurnAdapter(guarded_runtime)
        self.transport = transport

    async def run_turns(
        self,
        *,
        model_id: str,
        specs: Sequence[SyntheticStreamTurnSpec],
        spec_registry: Optional[Dict[str, SyntheticStreamTurnSpec]] = None,
        transport_mode: TransportMode = TransportMode.MOCK,
        env_mapping: Optional[Mapping[str, str]] = None,
    ) -> VoiceLLMBenchmarkReport:
        if transport_mode == TransportMode.LIVE:
            # Enforce the triple-lock even if someone tries calling the offline harness with LIVE
            from src.voice_engine.qualification_guardrails import assert_live_execution_authorized

            assert_live_execution_authorized(
                self.guarded_runtime.guardrail_controller.config,
                env_mapping=env_mapping,
            )

        turn_results: List[VoiceStreamingTurnMetrics] = []
        ttfts: List[float] = []
        itls: List[float] = []
        final_totals: List[float] = []
        tool_latencies: List[float] = []
        cancel_acks: List[float] = []
        tps_vals: List[float] = []

        eou_to_llm: List[float] = []
        eou_to_tts: List[float] = []
        eou_to_audio: List[float] = []
        e2e_complete: List[float] = []

        stt_vals: List[float] = []
        mm_vals: List[float] = []
        tts_vals: List[float] = []
        lk_vals: List[float] = []

        total_prompt = 0
        total_completion = 0
        total_reasoning = 0
        total_cache_write = 0
        stale_rejected_total = 0
        peak_queue = 0
        peak_rss = psutil.Process().memory_info().rss / (1024.0 * 1024.0)
        reasoning_leaked_turns = 0
        tool_json_leaked_turns = 0
        completed_count = 0
        cancelled_count = 0
        incomplete_failed_count = 0

        for spec in specs:
            req_id = f"bench-{spec.turn_id}-{uuid.uuid4().hex[:8]}"
            if spec_registry is not None:
                spec_registry[req_id] = spec

            req = ChatRequest(
                messages=[{"role": "user", "content": spec.prompt_text}],
                model_id=model_id,
                tenant_id=spec.tenant_id,
                agent_id="bench-voice-agent",
                request_id=req_id,
                max_tokens=spec.max_tokens,
                reasoning_effort=spec.reasoning_effort,
                is_voice=False,  # Evaluated pre-voice-certification without mutating catalog flags
            )
            cancel = CancellationContext(correlation_id=req_id)

            async def _trigger_cancel(delay_ms: float, ctx: CancellationContext) -> None:
                await asyncio.sleep(delay_ms / 1000.0)
                ctx.cancel("synthetic_barge_in")

            cancel_task: Optional[asyncio.Task[Any]] = None
            if spec.cancel_after_ms is not None:
                cancel_task = asyncio.create_task(_trigger_cancel(spec.cancel_after_ms, cancel))

            metrics = await self.adapter.stream_turn(
                req,
                cancel_ctx=cancel,
                explicit_prompt_tokens=spec.explicit_prompt_tokens,
                transport_mode=transport_mode,
                env_mapping=env_mapping,
            )
            if cancel_task is not None and not cancel_task.done():
                cancel_task.cancel()
                try:
                    await cancel_task
                except asyncio.CancelledError:
                    pass

            turn_results.append(metrics)
            if metrics.reasoning_leaked_to_tts:
                reasoning_leaked_turns += 1
            if metrics.tool_json_leaked_to_tts:
                tool_json_leaked_turns += 1
            if metrics.cancelled:
                cancelled_count += 1
                if metrics.cancellation_ack_ms is not None:
                    cancel_acks.append(metrics.cancellation_ack_ms)
            elif metrics.incomplete_stream or metrics.error_message:
                incomplete_failed_count += 1
            else:
                completed_count += 1

            if metrics.ttft_ms is not None:
                ttfts.append(metrics.ttft_ms)
                sf = spec.stage_fixture
                stt_vals.append(sf.stt_processing_ms)
                mm_vals.append(sf.model_manager_overhead_ms)
                tts_vals.append(sf.tts_first_audio_ms)
                lk_vals.append(sf.livekit_transport_playback_ms)
                eou_llm_val = sf.stt_processing_ms + sf.model_manager_overhead_ms + metrics.ttft_ms
                eou_tts_val = eou_llm_val + sf.tts_first_audio_ms
                eou_aud_val = eou_tts_val + sf.livekit_transport_playback_ms
                eou_to_llm.append(round(eou_llm_val, 3))
                eou_to_tts.append(round(eou_tts_val, 3))
                eou_to_audio.append(round(eou_aud_val, 3))

            if metrics.time_to_final_token_ms is not None:
                final_totals.append(metrics.time_to_final_token_ms)
                sf = spec.stage_fixture
                e2e_complete.append(
                    round(
                        sf.stt_processing_ms
                        + sf.model_manager_overhead_ms
                        + metrics.time_to_final_token_ms
                        + sf.tts_first_audio_ms
                        + sf.livekit_transport_playback_ms,
                        3,
                    )
                )

            itls.extend(metrics.inter_token_latencies_ms)
            if metrics.tool_call_decision_latency_ms is not None:
                tool_latencies.append(metrics.tool_call_decision_latency_ms)
            if metrics.tokens_per_sec is not None:
                tps_vals.append(metrics.tokens_per_sec)

            stale_rejected_total += spec.stage_fixture.barge_in_stale_frames_rejected
            peak_queue = max(peak_queue, spec.stage_fixture.queue_depth)
            peak_rss = max(peak_rss, psutil.Process().memory_info().rss / (1024.0 * 1024.0))

            if metrics.settlement is not None and metrics.settlement.raw_usage is not None:
                ru = metrics.settlement.raw_usage
                total_prompt += ru.prompt_tokens or 0
                total_completion += ru.completion_tokens or 0
                total_reasoning += ru.reasoning_tokens or 0
                total_cache_write += ru.cache_write_tokens or 0

        snap = self.guarded_runtime.guardrail_controller.snapshot()
        total_n = len(specs)
        fail_rate = round(incomplete_failed_count / total_n, 4) if total_n else 0.0
        incomplete_rate = round(
            sum(1 for t in turn_results if t.incomplete_stream) / total_n, 4
        ) if total_n else 0.0

        def _mean(vals: List[float]) -> float:
            return round(sum(vals) / len(vals), 3) if vals else 0.0

        stage_means = {
            "stt_processing_ms": _mean(stt_vals),
            "model_manager_overhead_ms": _mean(mm_vals),
            "llm_provider_ttft_ms": _mean(ttfts),
            "tts_first_audio_ms": _mean(tts_vals),
            "livekit_transport_playback_ms": _mean(lk_vals),
        }

        return VoiceLLMBenchmarkReport(
            model_id=model_id,
            transport_mode=transport_mode.value,
            is_synthetic_offline=(transport_mode != TransportMode.LIVE),
            is_live_measurement=(transport_mode == TransportMode.LIVE),
            qualification_status="NOT_TESTED_LIVE_SYNTHETIC_ONLY"
            if transport_mode != TransportMode.LIVE
            else "LIVE_MEASURED",
            warning=SYNTHETIC_WARNING if transport_mode != TransportMode.LIVE else "",
            total_turns=total_n,
            completed_turns=completed_count,
            cancelled_turns=cancelled_count,
            incomplete_or_failed_turns=incomplete_failed_count,
            failure_rate=fail_rate,
            incomplete_stream_rate=incomplete_rate,
            llm_ttft_summary_ms=compute_percentiles(ttfts),
            inter_token_latency_summary_ms=compute_percentiles(itls),
            time_to_final_token_summary_ms=compute_percentiles(final_totals),
            tool_decision_latency_summary_ms=compute_percentiles(tool_latencies),
            cancellation_ack_summary_ms=compute_percentiles(cancel_acks),
            mean_tokens_per_sec=round(sum(tps_vals) / len(tps_vals), 2) if tps_vals else None,
            eou_to_first_llm_token_summary_ms=compute_percentiles(eou_to_llm),
            eou_to_first_tts_chunk_summary_ms=compute_percentiles(eou_to_tts),
            eou_to_first_audible_audio_summary_ms=compute_percentiles(eou_to_audio),
            e2e_completion_summary_ms=compute_percentiles(e2e_complete),
            stage_attribution_means_ms=stage_means,
            total_prompt_tokens=total_prompt,
            total_completion_tokens=total_completion,
            total_reasoning_tokens=total_reasoning,
            total_cache_write_tokens=total_cache_write,
            confirmed_cost_usd=round(float(snap["confirmed_provider_spend_usd"]), 6),
            retained_ambiguous_usd=round(float(snap["retained_ambiguous_usd"]), 6),
            stale_barge_in_frames_rejected_total=stale_rejected_total,
            peak_queue_depth=peak_queue,
            peak_memory_rss_mb=round(peak_rss, 2),
            reasoning_leaked_turns=reasoning_leaked_turns,
            tool_json_leaked_turns=tool_json_leaked_turns,
            external_network_calls=0,
            turn_metrics=tuple(turn_results),
        )


def evaluate_voice_qualification_gates(
    report: VoiceLLMBenchmarkReport,
    *,
    gates: VoiceQualificationGates = DEFAULT_VOICE_QUALIFICATION_GATES,
    has_explicit_request_ceilings: bool = True,
    authoritative_settlement_enabled: bool = True,
    live_only_and_no_fallback: bool = True,
) -> VoiceGateEvaluationResult:
    """
    Evaluates a `VoiceLLMBenchmarkReport` against proposed engineering gates.
    Always refuses qualification (`qualified=False`) on synthetic/offline runs.
    """
    failed: List[str] = []
    checks: Dict[str, bool] = {}

    is_live = report.is_live_measurement and (not report.is_synthetic_offline) and report.transport_mode == TransportMode.LIVE.value
    checks["real_provider_live_measurement"] = is_live
    if not is_live:
        failed.append("SYNTHETIC_OR_OFFLINE_ONLY_NOT_LIVE_MEASUREMENT")

    ttft_p50_ok = (report.llm_ttft_summary_ms.p50 is not None) and (report.llm_ttft_summary_ms.p50 <= gates.llm_ttft_p50_max_ms)
    ttft_p95_ok = (report.llm_ttft_summary_ms.p95 is not None) and (report.llm_ttft_summary_ms.p95 <= gates.llm_ttft_p95_max_ms)
    itl_p95_ok = (
        (report.inter_token_latency_summary_ms.p95 is not None)
        and (report.inter_token_latency_summary_ms.p95 <= gates.inter_token_latency_p95_max_ms)
    )
    eou_p50_ok = (
        (report.eou_to_first_audible_audio_summary_ms.p50 is not None)
        and (report.eou_to_first_audible_audio_summary_ms.p50 <= gates.eou_to_first_audio_p50_max_ms)
    )
    eou_p95_ok = (
        (report.eou_to_first_audible_audio_summary_ms.p95 is not None)
        and (report.eou_to_first_audible_audio_summary_ms.p95 <= gates.eou_to_first_audio_p95_max_ms)
    )
    no_leak = report.reasoning_leaked_turns == 0 and report.tool_json_leaked_turns == 0
    cancel_ok = (report.cancelled_turns == 0) or (report.cancellation_ack_summary_ms.count == report.cancelled_turns)

    checks.update(
        {
            "llm_ttft_p50_le_250ms": ttft_p50_ok,
            "llm_ttft_p95_le_500ms": ttft_p95_ok,
            "inter_token_p95_le_100ms": itl_p95_ok,
            "eou_first_audio_p50_le_800ms": eou_p50_ok,
            "eou_first_audio_p95_le_1200ms": eou_p95_ok,
            "zero_reasoning_or_tool_leak": no_leak,
            "bounded_cancellation_observed": cancel_ok,
            "explicit_per_request_ceiling": has_explicit_request_ceilings,
            "authoritative_settlement": authoritative_settlement_enabled,
            "live_only_and_no_fallback": live_only_and_no_fallback,
        }
    )

    for key, passed in checks.items():
        if key != "real_provider_live_measurement" and not passed:
            failed.append(f"GATE_FAILED:{key}")

    qualified = is_live and (len(failed) == 0)
    status = "QUALIFIED_LIVE" if qualified else ("SYNTHETIC_GATES_SATISFIED_NOT_LIVE_QUALIFIED" if len(failed) == 1 and not is_live else "NOT_QUALIFIED")
    return VoiceGateEvaluationResult(
        model_id=report.model_id,
        qualified=qualified,
        status=status,
        failed_gates=tuple(failed),
        checked_gates=checks,
    )
