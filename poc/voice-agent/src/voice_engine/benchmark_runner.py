"""
Opt-In Real Provider Qualification Benchmark Runner (Phase 3C.2 + Phase 3C.4B Step 1).

Strict Safety Policy:
- `REAL_PROVIDER_BENCHMARKS_ENABLED` defaults to `"false"`.
- `NEXUS_PHASE3C4B_LIVE_AUTHORIZED` defaults to `"false"`.
- Live provider calls require BOTH environment flags, `allow_live_execution=True`,
  passing credential-mode preflight, and atomic budget/request reservation.
- Never issues paid API calls inside automated unit/integration test runs.
- Never mixes `MOCK`, `INJECTED`, and `LIVE` measurements or reports simulated spend as
  confirmed real provider spend.
"""

from __future__ import annotations

import os
import time
import uuid
from typing import Any, Dict, List, Mapping, Optional

from src.voice_engine.contracts import (
    CancellationContext,
    EngineOperation,
    SpeechGenerationRequest,
    SpeechUsageMetrics,
    TransportMode,
    VoiceSessionContext,
)
from src.voice_engine.interfaces import (
    SpeechProviderFailureError,
    SpeechTimeoutError,
    SpeechUnauthorizedError,
    StreamingTTSEngine,
)
from src.voice_engine.observability import VoiceObservabilityCollector, compute_percentiles
from src.voice_engine.provider_adapters import resolve_engine_transport_mode
from src.voice_engine.qualification_guardrails import (
    ReservationOutcome,
    SandboxGuardrailConfig,
    SandboxGuardrailController,
    assert_live_execution_authorized,
    bind_live_connection_permit,
    issue_live_connection_permit,
    settle_live_permit,
    validate_credential_mode_preflight,
)


def is_real_provider_benchmark_enabled(env_mapping: Optional[Mapping[str, str]] = None) -> bool:
    env = env_mapping if env_mapping is not None else os.environ
    return (env.get("REAL_PROVIDER_BENCHMARKS_ENABLED") or "false").strip().lower() == "true"


def is_live_benchmark_suite_authorized(env_mapping: Optional[Mapping[str, str]] = None) -> bool:
    env = env_mapping if env_mapping is not None else os.environ
    bench_ok = (env.get("REAL_PROVIDER_BENCHMARKS_ENABLED") or "false").strip().lower() == "true"
    auth_ok = (env.get("NEXUS_PHASE3C4B_LIVE_AUTHORIZED") or "false").strip().lower() == "true"
    return bench_ok and auth_ok


async def run_tts_qualification_benchmark(
    *,
    engine: StreamingTTSEngine,
    text_prompts: List[str],
    voice_id: str,
    tenant_id: str = "rd-benchmark-tenant",
    api_key_present: bool = False,
    credential_mode: Optional[str] = None,
    guardrail_config: Optional[SandboxGuardrailConfig] = None,
    guardrail_controller: Optional[SandboxGuardrailController] = None,
    pricing_usd_per_request: Optional[Mapping[str, float]] = None,
    central_sources: Optional[Mapping[str, Optional[str]]] = None,
    tenant_sources: Optional[Mapping[str, Mapping[str, Optional[str]]]] = None,
    expected_mode_by_tenant: Optional[Mapping[str, str]] = None,
    env_mapping: Optional[Mapping[str, str]] = None,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Executes a TTS qualification sweep with explicit transport attribution and fail-closed
    credential/spend/request guardrails.

    - Legacy Phase 3C.2 invocations (omitting `credential_mode` and `guardrail_config`)
      still fail closed with `SpeechUnauthorizedError` unless live benchmarks are enabled
      AND `api_key_present=True`.
    - Live (`TransportMode.LIVE`) execution is blocked unless ALL of
      `REAL_PROVIDER_BENCHMARKS_ENABLED=true`, `NEXUS_PHASE3C4B_LIVE_AUTHORIZED=true`,
      and `guardrail_config.allow_live_execution=True` are satisfied.
    """
    transport_mode = resolve_engine_transport_mode(engine)

    # Preserve fail-closed Phase 3C.2 contract for direct legacy calls & all LIVE requests
    if credential_mode is None and guardrail_config is None and guardrail_controller is None:
        if not is_real_provider_benchmark_enabled(env_mapping=env_mapping):
            raise SpeechUnauthorizedError(
                "Real provider benchmarks disabled by default (REAL_PROVIDER_BENCHMARKS_ENABLED != true)."
            )
        if transport_mode == TransportMode.LIVE and not is_live_benchmark_suite_authorized(env_mapping=env_mapping):
            raise SpeechUnauthorizedError(
                "Live provider benchmark suite requires NEXUS_PHASE3C4B_LIVE_AUTHORIZED=true."
            )
        if not api_key_present:
            raise SpeechUnauthorizedError(
                "Refusing to run real provider benchmark without explicit authorized credentials."
            )

    cfg = guardrail_controller.config if guardrail_controller is not None else (guardrail_config or SandboxGuardrailConfig())
    engine_id = engine.capabilities().engine_id
    full_provider_key = engine.capabilities().provider_name.lower()
    provider_base_key = full_provider_key.split(":", 1)[0].strip()

    preflight_meta: Optional[Dict[str, Any]] = None
    if credential_mode is not None or transport_mode == TransportMode.LIVE:
        preflight = validate_credential_mode_preflight(
            credential_mode=credential_mode,
            providers=(provider_base_key,),
            tenant_id=tenant_id,
            central_sources=central_sources,
            tenant_sources=tenant_sources,
            env_mapping=env_mapping,
            expected_mode_by_tenant=expected_mode_by_tenant,
        )
        preflight_meta = {
            "passed": preflight.passed,
            "credential_mode": preflight.credential_mode,
            "tenant_id": preflight.tenant_id,
            "verified_providers": list(preflight.verified_providers),
            "provider_sources": dict(preflight.provider_sources),
            "network_calls_attempted": preflight.network_calls_attempted,
        }

    if transport_mode == TransportMode.LIVE:
        assert_live_execution_authorized(cfg, env_mapping=env_mapping)

    controller = guardrail_controller
    if controller is None and (pricing_usd_per_request is not None or guardrail_config is not None or credential_mode is not None):
        controller = SandboxGuardrailController(
            config=cfg,
            pricing_usd_per_request=pricing_usd_per_request,
        )

    collector = VoiceObservabilityCollector()
    ttfas: List[float] = []
    rtfs: List[float] = []
    errors: List[str] = []
    run_session_id = session_id or f"bench-sess-{uuid.uuid4().hex[:8]}"

    if controller is not None:
        controller.acquire_session_slot(run_session_id)

    try:
        pricing_lookup_key = (
            full_provider_key
            if pricing_usd_per_request and full_provider_key in pricing_usd_per_request
            else (
                full_provider_key
                if controller is not None and full_provider_key in getattr(controller, "_pricing", {})
                else provider_base_key
            )
        )
        for idx, prompt in enumerate(text_prompts):
            permit = None
            reservation = None
            if controller is not None:
                permit = issue_live_connection_permit(
                    controller,
                    provider=pricing_lookup_key,
                    operation="tts_stream",
                    tenant_id=tenant_id,
                    session_id=f"{run_session_id}-{idx}",
                    transport_mode=transport_mode,
                    is_prompt=True,
                    env_mapping=env_mapping,
                )
                reservation = controller._reservations[permit.reservation_id]

            session = VoiceSessionContext(
                tenant_id=tenant_id,
                agent_id="bench-agent",
                session_id=f"{run_session_id}-{idx}",
                correlation_id=f"corr-bench-{idx}",
                principal_id="rd-bench-runner",
                fencing_generation=1,
                sample_rate=engine.capabilities().native_sample_rate,
            )
            req = SpeechGenerationRequest(
                tenant_id=tenant_id,
                agent_id="bench-agent",
                session_id=session.session_id,
                correlation_id=session.correlation_id,
                utterance_id=f"utt-{idx}",
                text=prompt,
                engine_id=engine_id,
                voice_id=voice_id,
                target_sample_rate=session.sample_rate,
                allow_fallback=False,
            )
            cancel = CancellationContext(correlation_id=session.correlation_id)

            prompt_ttfa: Optional[float] = None
            prompt_rtf: Optional[float] = None
            t0 = time.monotonic_ns()
            try:
                with bind_live_connection_permit(permit):
                    async for chunk in engine.synthesize_stream(req, session, cancel):
                        if chunk.ttfa_ms is not None and prompt_ttfa is None:
                            prompt_ttfa = chunk.ttfa_ms
                            ttfas.append(chunk.ttfa_ms)
                        if chunk.is_final and chunk.rtf is not None:
                            prompt_rtf = chunk.rtf
                            rtfs.append(chunk.rtf)
                tts_ms = (time.monotonic_ns() - t0) / 1_000_000.0
                collector.record(
                    SpeechUsageMetrics(
                        tenant_id=tenant_id,
                        agent_id="bench-agent",
                        session_id=session.session_id,
                        correlation_id=session.correlation_id,
                        operation=EngineOperation.STREAMING_TTS,
                        engine_id=engine_id,
                        model_id=engine.capabilities().provider_name,
                        is_mock=(transport_mode == TransportMode.MOCK),
                        transport_mode=transport_mode,
                        ttfa_ms=prompt_ttfa,
                        tts_latency_ms=tts_ms,
                        rtf=prompt_rtf,
                    )
                )
                if controller is not None and permit is not None:
                    settle_live_permit(permit, outcome=ReservationOutcome.CONFIRMED)
            except SpeechTimeoutError as exc:
                errors.append(type(exc).__name__)
                if controller is not None and permit is not None:
                    settle_live_permit(permit, outcome=ReservationOutcome.TIMEOUT)
            except SpeechProviderFailureError as exc:
                errors.append(type(exc).__name__)
                if controller is not None and permit is not None:
                    settle_live_permit(permit, outcome=ReservationOutcome.AMBIGUOUS)
            except Exception as exc:
                errors.append(type(exc).__name__)
                if controller is not None and permit is not None:
                    settle_live_permit(
                        permit,
                        outcome=(
                            ReservationOutcome.FAILED_BEFORE_DISPATCH
                            if not permit.dispatched
                            else ReservationOutcome.AMBIGUOUS
                        ),
                    )
    finally:
        if controller is not None:
            controller.release_session_slot(run_session_id)

    summary = collector.summary()
    raw_snap = controller.snapshot() if controller is not None else None
    spend_report: Optional[Dict[str, Any]] = None
    if raw_snap is not None:
        is_live = transport_mode == TransportMode.LIVE
        spend_report = {
            "currency": raw_snap["currency"],
            "max_spend_usd": raw_snap["max_spend_usd"],
            "estimated_reserved_usd": raw_snap["estimated_reserved_usd"],
            "retained_ambiguous_usd": raw_snap["retained_ambiguous_usd"],
            # Never report simulated MOCK/INJECTED spend as confirmed real provider spend
            "simulated_estimated_spend_usd": 0.0 if is_live else raw_snap["confirmed_provider_spend_usd"],
            "confirmed_provider_spend_usd": raw_snap["confirmed_provider_spend_usd"] if is_live else 0.0,
            "remaining_budget_usd": raw_snap["remaining_budget_usd"],
            "requests_dispatched": raw_snap["requests_dispatched"],
            "prompts_dispatched": raw_snap["prompts_dispatched"],
            "sessions_started": raw_snap["sessions_started"],
            "active_sessions": raw_snap["active_sessions"],
        }

    return {
        "engine_id": engine_id,
        "transport_mode": transport_mode.value,
        "sample_count": len(text_prompts),
        "ttfa_ms": compute_percentiles(ttfas),
        "rtf": compute_percentiles(rtfs),
        "by_transport_mode": summary["by_transport_mode"],
        "transport_mode_counts": summary["transport_mode_counts"],
        "credential_preflight": preflight_meta,
        "guardrail_summary": spend_report,
        "error_count": len(errors),
        "preliminary": len(text_prompts) < 30,
        "executed_at_epoch": time.time(),
    }
