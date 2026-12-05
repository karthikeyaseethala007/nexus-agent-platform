"""
Phase 3C.4D Step 1 Offline Tests: Voice Candidate Assessment & Benchmark Harness.

Strictly offline (zero external DNS/sockets/HTTP/WebSocket calls; $0.00 spend).
Verifies:
1. Repository candidate assessment preserves Astra Pro `is_voice_certified=False`,
   marks unverified prices/slugs `UNKNOWN`, and never claims live qualification.
2. First-token (TTFT) & inter-token latency (p50/p95/p99) deterministic measurements.
3. Clean stream completion and incomplete/missing-usage/aborted SSE handling (`UNKNOWN` retention).
4. Bounded cancellation propagation & ack timing.
5. Tool-call boundary handling & exclusion from spoken TTS stream.
6. Reasoning metadata (`reasoning_details`) exclusion from spoken TTS stream.
7. Guarded OpenRouter accounting integration + explicit per-request cost ceiling.
8. Strict tenant isolation across concurrent/sequential benchmark turns.
9. Zero fallback to mock in `LIVE_ONLY` mode & live triple-lock refusal on offline harness.
10. Stage separation (LLM vs STT/TTS/LiveKit) and refusal of live gate qualification on synthetic runs.
"""

from __future__ import annotations

import json
import socket
from typing import Any, Dict, List, Optional

import httpx
import pytest
import websockets

from src.core.model_manager import (
    ChatRequest,
    CredentialMode,
    ExecutionMode,
    MockProviderAdapter,
    ModelManager,
    ProviderNotConfiguredError,
    ProviderType,
)
from src.core.pricing_catalogue import ProcessingMode, PricingCatalogue, VerificationStatus, VersionedPricingRecord
from src.voice_engine.contracts import TransportMode
from src.voice_engine.openrouter_accounting import (
    GuardedOpenRouterAdapter,
    GuardedOpenRouterRuntime,
    OpenRouterBudgetPolicy,
    OpenRouterSettlementLedger,
    SettlementStatus,
)
from src.voice_engine.qualification_guardrails import (
    DEFAULT_SANDBOX_MAX_SPEND_USD,
    GPT62_ASTRA_PRO_MODEL_ID,
    GuardrailErrorCode,
    QualificationGuardrailError,
    SandboxGuardrailConfig,
    SandboxGuardrailController,
    register_gpt62_astra_pro_model,
)
from src.voice_engine.voice_model_qualification import (
    DEFAULT_VOICE_QUALIFICATION_GATES,
    OfflineVoiceBenchmarkHarness,
    StageLatencyFixture,
    SyntheticStreamTurnSpec,
    VoiceStreamingTurnAdapter,
    _DeterministicSSEMockTransport,
    assess_repository_voice_candidates,
    evaluate_voice_qualification_gates,
)


@pytest.fixture(autouse=True)
def _block_external_network(monkeypatch: pytest.MonkeyPatch) -> Dict[str, int]:
    attempts = {"blocked": 0}
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect
    real_async_send = httpx.AsyncClient.send

    def _guard_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if str(host) in ("127.0.0.1", "localhost", "::1"):
            return real_getaddrinfo(host, *args, **kwargs)
        attempts["blocked"] += 1
        raise AssertionError(f"External DNS lookup forbidden: {host}")

    def _guard_connect(sock: socket.socket, addr: Any) -> Any:
        host = addr[0] if isinstance(addr, tuple) and addr else str(addr)
        if str(host) in ("127.0.0.1", "localhost", "::1") or str(host).startswith("/"):
            return real_connect(sock, addr)
        attempts["blocked"] += 1
        raise AssertionError(f"External socket connect forbidden: {addr}")

    def _deny(op: str):
        def _fn(*args: Any, **kwargs: Any) -> Any:
            attempts["blocked"] += 1
            raise AssertionError(f"External network operation forbidden: {op}")

        return _fn

    async def _guard_async_send(self_client: httpx.AsyncClient, request: httpx.Request, *args: Any, **kwargs: Any) -> Any:
        transport = getattr(self_client, "_transport", None)
        if "_InterceptingAsyncTransport" in type(transport).__name__ or "_DeterministicSSEMockTransport" in type(transport).__name__:
            return await real_async_send(self_client, request, *args, **kwargs)
        attempts["blocked"] += 1
        raise AssertionError("External HTTPX send forbidden in Phase 3C.4D Step 1")

    monkeypatch.setattr(socket, "getaddrinfo", _guard_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", _guard_connect)
    monkeypatch.setattr(socket, "create_connection", _deny("socket.create_connection"))
    monkeypatch.setattr(websockets, "connect", _deny("websockets.connect"))
    monkeypatch.setattr(httpx.Client, "send", _deny("httpx.Client.send"))
    monkeypatch.setattr(httpx.AsyncClient, "send", _guard_async_send)
    return attempts


def _build_offline_harness(
    *,
    register_gpt4o_mini_fixture_pricing: bool = True,
    max_request_cost_usd: Optional[float] = 5.0,
) -> tuple[ModelManager, SandboxGuardrailController, GuardedOpenRouterRuntime, Dict[str, SyntheticStreamTurnSpec], OfflineVoiceBenchmarkHarness]:
    pc = PricingCatalogue()
    mm = ModelManager(
        execution_mode=ExecutionMode.LIVE_ONLY,
        pricing_catalogue=pc,
        central_openrouter_key_resolver=lambda: "sk-or-offline-synthetic-key-never-logged",
    )
    register_gpt62_astra_pro_model(mm, pc)
    if register_gpt4o_mini_fixture_pricing:
        # Offline synthetic PricingCatalogue entry matching ModelManager default metadata (cache_write still UNKNOWN)
        pc.add_record(
            VersionedPricingRecord(
                provider="openrouter",
                model_id="openai/gpt-4o-mini",
                display_name="GPT-4o Mini (Offline Test Fixture)",
                region="global",
                api_product="OpenRouter Unified API (Offline Synthetic)",
                standard_input_usd_per_m=0.15,
                standard_output_usd_per_m=0.60,
                cached_input_usd_per_m=0.075,
                cache_write_usd_per_m=None,
                context_length_tier="standard",
                processing_mode=ProcessingMode.STANDARD_REALTIME,
                effective_date="2026-11-28",
                source_url="https://openrouter.ai/api/v1/models",
                verification_status=VerificationStatus.VERIFIED,
                last_verified_at="2026-11-28",
            )
        )

    for tenant in ("tenant-voice-a", "tenant-voice-b"):
        mm.set_tenant_credential_mode(tenant, CredentialMode.CENTRAL.value)
        mm.set_tenant_quota_usd(tenant, DEFAULT_SANDBOX_MAX_SPEND_USD)

    spec_registry: Dict[str, SyntheticStreamTurnSpec] = {}
    transport = _DeterministicSSEMockTransport(spec_registry)
    adapter = GuardedOpenRouterAdapter(http_transport=transport)
    mm.register_adapter(ProviderType.OPENROUTER, adapter)

    cfg = SandboxGuardrailConfig(
        max_spend_usd=DEFAULT_SANDBOX_MAX_SPEND_USD,
        max_requests=100,
        max_prompts=50,
        max_request_cost_usd=max_request_cost_usd,
        allow_live_execution=False,
    )
    ctrl = SandboxGuardrailController(config=cfg)
    runtime = GuardedOpenRouterRuntime(
        model_manager=mm,
        guardrail_controller=ctrl,
        ledger=OpenRouterSettlementLedger(),
        policy=OpenRouterBudgetPolicy(max_request_cost_usd=max_request_cost_usd),
    )
    harness = OfflineVoiceBenchmarkHarness(guarded_runtime=runtime, transport=transport)
    return mm, ctrl, runtime, spec_registry, harness


def test_01_candidate_assessment_preserves_astra_pro_non_voice_and_marks_unknowns() -> None:
    mm = ModelManager(execution_mode=ExecutionMode.LIVE_ONLY)
    pc = PricingCatalogue()
    register_gpt62_astra_pro_model(mm, pc)

    assessments = {a.model_id: a for a in assess_repository_voice_candidates(mm, pc)}

    # Astra Pro remains not voice-certified and retains reasoning continuity notes
    astra = assessments[GPT62_ASTRA_PRO_MODEL_ID]
    assert astra.catalog_is_voice_certified_flag is False
    assert mm.catalog[GPT62_ASTRA_PRO_MODEL_ID].is_voice_certified is False
    assert astra.qualification_status == "BLOCKED_NON_VOICE_CERTIFIED"
    assert astra.pricing_catalogue_verified is True
    assert astra.cache_write_pricing_status == "VERIFIED"

    # Static OpenRouter voice candidates are NOT declared live-qualified and have UNKNOWN cache_write pricing
    mini = assessments["openai/gpt-4o-mini"]
    assert mini.gateway_compatible is True
    assert mini.streaming_token_support is True
    assert mini.reasoning_controllability == "NO_REASONING_OVERHEAD"
    assert mini.pricing_catalogue_verified is True
    assert mini.cache_write_pricing_status == "UNKNOWN"
    assert mini.guarded_accounting_compatible is True
    assert mini.qualification_status == "NOT_TESTED_LIVE_CANDIDATE"

    # Direct provider entries must NOT invent OpenRouter gateway slugs
    luna = assessments["gpt-6-luna"]
    assert luna.gateway_compatible is False
    assert luna.qualification_status == "NON_GATEWAY_DIRECT"


@pytest.mark.asyncio
async def test_02_offline_benchmark_ttft_itl_percentiles_and_stage_separation() -> None:
    _, ctrl, _, specs, harness = _build_offline_harness()

    turns = [
        SyntheticStreamTurnSpec(
            turn_id=f"t-{i}",
            tenant_id="tenant-voice-a",
            model_id="openai/gpt-4o-mini",
            prompt_text="What is my balance?",
            explicit_prompt_tokens=200,
            max_tokens=128,
            token_deltas=("Your ", "balance ", "is ", "ready."),
            ttft_delay_ms=25.0 + i * 5.0,
            inter_token_delays_ms=(10.0, 12.0, 14.0),
            usage={
                "prompt_tokens": 200,
                "completion_tokens": 20,
                "total_tokens": 220,
            },
            stage_fixture=StageLatencyFixture(
                stt_processing_ms=65.0,
                model_manager_overhead_ms=2.0,
                tts_first_audio_ms=90.0,
                livekit_transport_playback_ms=35.0,
                barge_in_stale_frames_rejected=0,
                queue_depth=1,
            ),
        )
        for i in range(5)
    ]

    report = await harness.run_turns(
        model_id="openai/gpt-4o-mini",
        specs=turns,
        spec_registry=specs,
        transport_mode=TransportMode.MOCK,
    )

    assert report.is_synthetic_offline is True
    assert report.is_live_measurement is False
    assert report.external_network_calls == 0
    assert report.completed_turns == 5
    assert report.incomplete_or_failed_turns == 0
    assert report.llm_ttft_summary_ms.count == 5
    assert report.llm_ttft_summary_ms.p50 is not None and report.llm_ttft_summary_ms.p50 >= 25.0
    assert report.inter_token_latency_summary_ms.count == 15  # 3 inter-token intervals * 5 turns
    assert report.inter_token_latency_summary_ms.p95 is not None
    assert report.mean_tokens_per_sec is not None and report.mean_tokens_per_sec > 0.0

    # Clean stage separation: EOU-to-audio > LLM TTFT by explicit STT+MM+TTS+LK offsets
    assert report.stage_attribution_means_ms["stt_processing_ms"] == 65.0
    assert report.stage_attribution_means_ms["tts_first_audio_ms"] == 90.0
    assert report.stage_attribution_means_ms["livekit_transport_playback_ms"] == 35.0
    assert report.eou_to_first_audible_audio_summary_ms.p50 > report.llm_ttft_summary_ms.p50 + 180.0

    # Synthetic benchmark MUST NOT qualify a model for live voice
    gate_eval = evaluate_voice_qualification_gates(report)
    assert gate_eval.qualified is False
    assert "SYNTHETIC_OR_OFFLINE_ONLY_NOT_LIVE_MEASUREMENT" in gate_eval.failed_gates
    assert gate_eval.checked_gates["llm_ttft_p50_le_250ms"] is True
    assert ctrl.snapshot()["confirmed_provider_spend_usd"] == report.confirmed_cost_usd > 0.0


@pytest.mark.asyncio
async def test_03_reasoning_details_and_tool_calls_excluded_from_spoken_tts() -> None:
    _, _, _, specs, harness = _build_offline_harness()
    secret_thought = "INTERNAL_CHAIN_OF_THOUGHT_DO_NOT_SPEAK"

    turn = SyntheticStreamTurnSpec(
        turn_id="leak-guard-03",
        tenant_id="tenant-voice-a",
        model_id=GPT62_ASTRA_PRO_MODEL_ID,
        prompt_text="Check order status",
        explicit_prompt_tokens=1_000,
        max_tokens=512,
        reasoning_effort="medium",
        reasoning_details=[{"type": "reasoning.text", "text": secret_thought}],
        tool_calls=[
            {"index": 0, "id": "call_order_99", "type": "function", "function": {"name": "get_order", "arguments": '{"id":"99"}'}}
        ],
        token_deltas=("Checking ", "your order."),
        usage={
            "prompt_tokens": 1_000,
            "completion_tokens": 400,
            "completion_tokens_details": {"reasoning_tokens": 350},
            "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 200},
            "total_tokens": 1_400,
        },
    )

    report = await harness.run_turns(
        model_id=GPT62_ASTRA_PRO_MODEL_ID,
        specs=[turn],
        spec_registry=specs,
        transport_mode=TransportMode.MOCK,
    )

    m = report.turn_metrics[0]
    assert m.spoken_text == "Checking your order."
    assert secret_thought not in m.spoken_text
    assert "call_order_99" not in m.spoken_text
    assert "get_order" not in m.spoken_text
    assert m.reasoning_leaked_to_tts is False
    assert m.tool_json_leaked_to_tts is False
    assert report.reasoning_leaked_turns == 0
    assert report.tool_json_leaked_turns == 0
    assert m.tool_call_decision_latency_ms is not None
    assert m.preserved_reasoning_details_count == 1
    assert len(m.preserved_tool_calls) == 1
    # Guarded OpenRouter accounting captured both reasoning_tokens and cache_write_tokens
    assert report.total_reasoning_tokens == 350
    assert report.total_cache_write_tokens == 200
    assert m.settlement is not None and m.settlement.status == SettlementStatus.SETTLED


@pytest.mark.asyncio
async def test_04_cancellation_propagation_and_incomplete_aborted_sse_retention() -> None:
    _, ctrl, _, specs, harness = _build_offline_harness()

    cancelled_turn = SyntheticStreamTurnSpec(
        turn_id="cancel-04",
        tenant_id="tenant-voice-a",
        model_id="openai/gpt-4o-mini",
        prompt_text="Long story",
        explicit_prompt_tokens=300,
        max_tokens=256,
        token_deltas=("Once ", "upon ", "a ", "time ", "end."),
        ttft_delay_ms=10.0,
        inter_token_delays_ms=(30.0, 30.0, 30.0, 30.0),
        cancel_after_ms=35.0,
        usage=None,
        emit_done=False,
    )
    missing_usage_turn = SyntheticStreamTurnSpec(
        turn_id="nousage-04",
        tenant_id="tenant-voice-a",
        model_id="openai/gpt-4o-mini",
        prompt_text="Short question",
        explicit_prompt_tokens=300,
        max_tokens=128,
        token_deltas=("Yes.",),
        usage=None,
        emit_done=True,
    )

    report = await harness.run_turns(
        model_id="openai/gpt-4o-mini",
        specs=[cancelled_turn, missing_usage_turn],
        spec_registry=specs,
        transport_mode=TransportMode.MOCK,
    )

    assert report.cancelled_turns == 1
    assert report.incomplete_or_failed_turns == 1
    assert report.cancellation_ack_summary_ms.count == 1
    assert report.cancellation_ack_summary_ms.max_val is not None and report.cancellation_ack_summary_ms.max_val < 150.0
    # Missing usage & cancelled stream must NEVER settle as $0.00 -> retained in ambiguous spend
    assert report.confirmed_cost_usd == 0.0
    assert report.retained_ambiguous_usd > 0.0
    assert ctrl.snapshot()["retained_ambiguous_usd"] == report.retained_ambiguous_usd


@pytest.mark.asyncio
async def test_05_ceiling_enforcement_tenant_isolation_and_live_lock_safety() -> None:
    # 1) Unset per-request ceiling fails closed before dispatch
    _, ctrl_nocap, _, specs_nc, harness_nc = _build_offline_harness(max_request_cost_usd=None)
    turn_ok = SyntheticStreamTurnSpec(
        turn_id="nc-05",
        tenant_id="tenant-voice-a",
        model_id="openai/gpt-4o-mini",
        prompt_text="hi",
        explicit_prompt_tokens=100,
        max_tokens=64,
        token_deltas=("hi",),
        usage={"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105},
    )
    report_nc = await harness_nc.run_turns(
        model_id="openai/gpt-4o-mini",
        specs=[turn_ok],
        spec_registry=specs_nc,
        transport_mode=TransportMode.MOCK,
    )
    assert report_nc.incomplete_or_failed_turns == 1
    assert "INVALID_BUDGET_CONFIG" in (report_nc.turn_metrics[0].error_message or "") or report_nc.turn_metrics[0].error_message is not None
    assert ctrl_nocap.snapshot()["requests_dispatched"] == 0

    # 2) Tenant isolation across tenant-voice-a vs tenant-voice-b + LIVE_ONLY mock prohibition
    mm, _, _, specs, harness = _build_offline_harness(max_request_cost_usd=5.0)
    with pytest.raises(ProviderNotConfiguredError):
        mm.register_adapter(ProviderType.MOCK, MockProviderAdapter())  # type: ignore[arg-type]

    t_a = dataclasses_replace_turn(turn_ok, turn_id="iso-a", tenant_id="tenant-voice-a")
    t_b = dataclasses_replace_turn(turn_ok, turn_id="iso-b", tenant_id="tenant-voice-b")
    rep = await harness.run_turns(
        model_id="openai/gpt-4o-mini",
        specs=[t_a, t_b],
        spec_registry=specs,
        transport_mode=TransportMode.MOCK,
    )
    assert rep.completed_turns == 2
    assert len(harness.guarded_runtime.ledger.list_records("tenant-voice-a")) == 1
    assert len(harness.guarded_runtime.ledger.list_records("tenant-voice-b")) == 1

    # 3) Attempting TransportMode.LIVE with live flags off fails closed immediately
    with pytest.raises(QualificationGuardrailError) as live_exc:
        await harness.run_turns(
            model_id="openai/gpt-4o-mini",
            specs=[t_a],
            spec_registry=specs,
            transport_mode=TransportMode.LIVE,
            env_mapping={},
        )
    assert live_exc.value.code == GuardrailErrorCode.LIVE_EXECUTION_DISABLED


def dataclasses_replace_turn(spec: SyntheticStreamTurnSpec, **changes: Any) -> SyntheticStreamTurnSpec:
    import dataclasses

    return dataclasses.replace(spec, **changes)
