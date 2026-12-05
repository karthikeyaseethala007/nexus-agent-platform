"""
Stage 2 — Step 2D: Strict Adapter Enforcement & OpenRouter Ambiguous Reservation Reconciliation Audit Tests.
Offline / injected only.
"""

from __future__ import annotations

import asyncio
from livekit.plugins import cartesia as lk_cartesia
from livekit.plugins import deepgram as lk_deepgram
from livekit.plugins import elevenlabs as lk_elevenlabs
import pytest

from src.core.config_schema import ConfigurationError, RuntimeConstructionMode, load_and_validate_runtime_config
from src.core.livekit_agent import LiveKitVoiceAgent
from src.core.pricing_catalogue import PricingCatalogue
from src.speech.cartesia_tts import CartesiaTTS
from src.speech.deepgram_stt import DeepgramSTT
from src.speech.factory import build_speech_engines
from src.speech.mock_speech import MockSTT, MockTTS
from src.voice_engine.openrouter_accounting import (
    OpenRouterRawUsage,
    OpenRouterSettlementLedger,
    SettlementStatus,
)
from src.voice_engine.qualification_guardrails import (
    CartesiaCreditBudgetConfig,
    CartesiaSessionCreditTracker,
    GuardrailErrorCode,
    QualificationGuardrailError,
    ReservationOutcome,
    SandboxGuardrailConfig,
    SandboxGuardrailController,
    TransportMode,
)


@pytest.mark.asyncio
async def test_part_a_strict_mode_rejects_unguarded_plugins_and_preserves_test_injected():
    """Part A: Strict/production mode rejects unguarded LiveKit plugins and unguarded adapters; TEST_INJECTED allows mocks."""
    guarded_stt = DeepgramSTT(api_key="dg-test", max_audio_duration_sec=15.0, max_session_duration_sec=60.0)
    tracker = CartesiaSessionCreditTracker(
        tenant_id="tenant-2d",
        session_id="sess-2d",
        config=CartesiaCreditBudgetConfig(verified_remaining_credits=100, require_verified_balance_for_live=True),
    )
    guarded_tts = CartesiaTTS(api_key="ct-test", credit_tracker=tracker, transport_mode=TransportMode.LIVE)

    # 1. Valid guarded adapters succeed in strict_mode=True
    agent_ok = LiveKitVoiceAgent(
        room_name="r-2d",
        participant_identity="p-2d",
        tenant_id="tenant-2d",
        agent_id="agent-2d",
        stt=guarded_stt,
        tts=guarded_tts,
        strict_mode=True,
    )
    assert isinstance(agent_ok.session.stt, DeepgramSTT)
    assert isinstance(agent_ok.session.tts, CartesiaTTS)

    # 2. Unguarded LiveKit plugin adapters rejected in strict mode
    lk_stt = lk_deepgram.STT(api_key="dg-test")
    lk_tts = lk_cartesia.TTS(api_key="ct-test")
    lk_el = lk_elevenlabs.TTS(api_key="el-test")

    with pytest.raises(ConfigurationError, match="Unguarded LiveKit Deepgram plugin"):
        LiveKitVoiceAgent(
            room_name="r-2d", participant_identity="p-2d", tenant_id="tenant-2d", agent_id="agent-2d",
            stt=lk_stt, tts=guarded_tts, strict_mode=True,
        )
    with pytest.raises(ConfigurationError, match="Unguarded LiveKit TTS plugin"):
        LiveKitVoiceAgent(
            room_name="r-2d", participant_identity="p-2d", tenant_id="tenant-2d", agent_id="agent-2d",
            stt=guarded_stt, tts=lk_tts, strict_mode=True,
        )
    with pytest.raises(ConfigurationError, match="Unguarded LiveKit TTS plugin"):
        LiveKitVoiceAgent(
            room_name="r-2d", participant_identity="p-2d", tenant_id="tenant-2d", agent_id="agent-2d",
            stt=guarded_stt, tts=lk_el, strict_mode=True,
        )

    # 3. DeepgramSTT without duration limits and CartesiaTTS without credit_tracker rejected in strict mode
    with pytest.raises(ConfigurationError, match="max_audio_duration_sec"):
        LiveKitVoiceAgent(
            room_name="r-2d", participant_identity="p-2d", tenant_id="tenant-2d", agent_id="agent-2d",
            stt=DeepgramSTT(api_key="dg-test"), tts=guarded_tts, strict_mode=True,
        )
    with pytest.raises(ConfigurationError, match="CartesiaSessionCreditTracker"):
        LiveKitVoiceAgent(
            room_name="r-2d", participant_identity="p-2d", tenant_id="tenant-2d", agent_id="agent-2d",
            stt=guarded_stt, tts=CartesiaTTS(api_key="ct-test"), strict_mode=True,
        )

    # 4. TEST_INJECTED mode preserves MockSTT / MockTTS
    agent_test = LiveKitVoiceAgent(
        room_name="r-2d", participant_identity="p-2d", tenant_id="tenant-2d", agent_id="agent-2d",
        stt=MockSTT(), tts=MockTTS(), strict_mode=False, runtime_mode=RuntimeConstructionMode.TEST_INJECTED,
    )
    assert isinstance(agent_test.session.stt, MockSTT)


def test_part_a_build_speech_engines_rejects_unguarded_plugins_in_strict(monkeypatch):
    monkeypatch.setenv("NEXUS_ENV", "development")
    cfg = load_and_validate_runtime_config(role="worker")
    from dataclasses import replace
    strict_cfg = replace(cfg, strict_mode=True, env="production")
    with pytest.raises(ConfigurationError, match="prohibited"):
        build_speech_engines(strict_cfg, stt=lk_deepgram.STT(api_key="dg-test"))
    with pytest.raises(ConfigurationError, match="prohibited"):
        build_speech_engines(strict_cfg, tts=lk_cartesia.TTS(api_key="ct-test"))


@pytest.mark.asyncio
async def test_part_b_ambiguous_reservation_reconciliation_lifecycle():
    """
    Part B:
    - Ambiguous timeout/malformed usage retains reservation; expiry alone cannot release.
    - No authoritative evidence -> fails closed, stays UNKNOWN.
    - Authoritative zero usage -> settles 0.0, releases retained budget.
    - Authoritative confirmed usage -> settles exact cost once, idempotent under duplicates & concurrency.
    - Cross-tenant reconciliation rejected.
    - Process restart limitation verified (in-memory ledger/controller).
    """
    catalogue = PricingCatalogue()
    ctrl = SandboxGuardrailController(config=SandboxGuardrailConfig(max_spend_usd=1.0, max_request_cost_usd=0.25))
    ledger = OpenRouterSettlementLedger()

    # 1. Ambiguous timeout -> retained_ambiguous_usd > 0; expiry alone cannot release
    res1 = ctrl.reserve_request(provider="openrouter", transport_mode=TransportMode.INJECTED, explicit_estimated_cost_usd=0.05)
    bad_usage = OpenRouterRawUsage(
        request_id="req-amb-1", usage_present=False, prompt_tokens=None, completion_tokens=None,
        reasoning_tokens=None, cached_tokens=None, cache_write_tokens=None, total_tokens=None,
        billable_output_tokens=None, reasoning_included_in_completion=None, is_valid=False,
        validation_error="Timed out before usage",
    )
    rec1 = ledger.finalize_settlement(
        tenant_id="tenant-a", request_id="req-amb-1", model_id="openai/gpt-4o-mini",
        credential_mode="CENTRAL", streaming=False, raw_usage=bad_usage,
        pricing_catalogue=catalogue, guardrail_controller=ctrl, reservation=res1,
    )
    assert rec1.status == SettlementStatus.UNKNOWN
    assert ctrl.snapshot()["retained_ambiguous_usd"] == pytest.approx(0.05)

    # Settling again as duplicate/timeout does NOT release retained budget
    ctrl.settle_reservation(res1.reservation_id, outcome=ReservationOutcome.TIMEOUT)
    assert ctrl.snapshot()["retained_ambiguous_usd"] == pytest.approx(0.05)

    # 2. Reconciliation without authoritative evidence fails closed and keeps UNKNOWN
    with pytest.raises(QualificationGuardrailError) as no_ev_exc:
        ledger.reconcile_ambiguous_settlement(
            tenant_id="tenant-a", request_id="req-amb-1",
            guardrail_controller=ctrl, pricing_catalogue=catalogue,
        )
    assert no_ev_exc.value.code == GuardrailErrorCode.UNBOUNDED_REASONING_COST
    assert ledger.get("tenant-a", "req-amb-1").status == SettlementStatus.UNKNOWN
    assert ctrl.snapshot()["retained_ambiguous_usd"] == pytest.approx(0.05)

    # 3. Cross-tenant reconciliation rejected
    with pytest.raises(QualificationGuardrailError):
        ledger.reconcile_ambiguous_settlement(
            tenant_id="tenant-b", request_id="req-amb-1",
            guardrail_controller=ctrl, pricing_catalogue=catalogue, authoritative_zero_usage=True,
        )

    # 4. Authoritative zero-usage reconciliation releases retained budget safely
    rec1_zero = ledger.reconcile_ambiguous_settlement(
        tenant_id="tenant-a", request_id="req-amb-1",
        guardrail_controller=ctrl, pricing_catalogue=catalogue, authoritative_zero_usage=True,
    )
    assert rec1_zero.status == SettlementStatus.SETTLED
    assert rec1_zero.confirmed_cost_usd == 0.0
    assert ctrl.snapshot()["retained_ambiguous_usd"] == 0.0

    # 5. Confirmed usage + concurrent/duplicate reconciliation is idempotent (charged exactly once)
    res2 = ctrl.reserve_request(provider="openrouter", transport_mode=TransportMode.INJECTED, explicit_estimated_cost_usd=0.05)
    rec2 = ledger.finalize_settlement(
        tenant_id="tenant-a", request_id="req-amb-2", model_id="openai/gpt-4o-mini",
        credential_mode="CENTRAL", streaming=True, raw_usage=bad_usage,
        pricing_catalogue=catalogue, guardrail_controller=ctrl, reservation=res2,
    )
    assert rec2.status == SettlementStatus.UNKNOWN
    valid_usage = OpenRouterRawUsage(
        request_id="req-amb-2", usage_present=True, prompt_tokens=1000, completion_tokens=500,
        reasoning_tokens=0, cached_tokens=0, cache_write_tokens=0, total_tokens=1500,
        billable_output_tokens=500, reasoning_included_in_completion=True, is_valid=True,
    )

    async def _reconcile_once():
        return await asyncio.to_thread(
            ledger.reconcile_ambiguous_settlement,
            tenant_id="tenant-a", request_id="req-amb-2",
            guardrail_controller=ctrl, pricing_catalogue=catalogue,
            authoritative_raw_usage=valid_usage,
        )

    results = await asyncio.gather(*[_reconcile_once() for _ in range(5)])
    assert all(r.status == SettlementStatus.SETTLED for r in results)
    expected_cost = results[0].confirmed_cost_usd
    assert expected_cost > 0.0
    assert ctrl.snapshot()["confirmed_provider_spend_usd"] == pytest.approx(expected_cost)
    assert ctrl.snapshot()["retained_ambiguous_usd"] == 0.0

    # Audit log recorded every transition
    events = [e["event"] for e in ledger.audit_log("tenant-a")]
    assert "MARKED_UNKNOWN" in events
    assert "RECONCILE_REJECTED_NO_AUTHORITATIVE_EVIDENCE" in events
    assert "RECONCILED_ZERO_USAGE" in events
    assert "RECONCILED_CONFIRMED_USAGE" in events

    # 6. Verify process-restart limitation: fresh in-memory ledger does not retain prior process records
    restarted_ledger = OpenRouterSettlementLedger()
    assert restarted_ledger.get("tenant-a", "req-amb-2") is None
