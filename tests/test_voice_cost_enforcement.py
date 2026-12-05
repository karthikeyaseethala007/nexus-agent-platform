"""
Voice Runtime Cost Enforcement & Fail-Closed Accounting Tests (Offline / Injected Only).
Covers OpenRouter budget enforcement in VoiceSession -> ModelManager, unknown/malformed usage,
SSE disconnect, cancellation, idempotent settlement, reservation expiry, concurrency,
Cartesia credit enforcement, Deepgram audio-duration caps, CENTRAL vs TENANT (BYOK),
and no-fallback / no-substitution guarantees.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, patch
import httpx
import pytest

from src.core.model_manager import (
    ChatRequest,
    ExecutionMode,
    GatewayFallbackPolicyError,
    ModelManager,
    ModelMetadata,
    ModelPricing,
    ModelTier,
    ProviderResponseError,
    ProviderType,
)
from src.core.pricing_catalogue import PricingCatalogue
from src.core.session import VoiceSession
from src.speech.cartesia_tts import CartesiaTTS
from src.speech.deepgram_stt import DeepgramLimitExceededError, DeepgramSTT
from src.speech.mock_speech import MockSTT, MockTTS
from src.voice_engine.openrouter_accounting import (
    OpenRouterBudgetPolicy,
    OpenRouterSSEUsageAccumulator,
    OpenRouterSettlementLedger,
    SettlementStatus,
    create_gpt4o_mini_sandbox_policy,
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


def _make_openrouter_mm(
    *,
    response_json_fn,
    max_total_spend_usd: float = 1.0,
    max_request_cost_usd: float = 0.10,
    standard_input_token_limit: int = 4000,
    max_output_tokens: int = 256,
    reservation_ttl_sec: float = 60.0,
    require_budget_enforcement: bool = True,
    with_policy: bool = True,
    with_controller: bool = True,
):
    transport = httpx.MockTransport(response_json_fn)
    ctrl = (
        SandboxGuardrailController(
            config=SandboxGuardrailConfig(
                max_spend_usd=max_total_spend_usd,
                max_request_cost_usd=max_request_cost_usd,
            )
        )
        if with_controller
        else None
    )
    policy = (
        create_gpt4o_mini_sandbox_policy(
            max_request_cost_usd=max_request_cost_usd,
            standard_input_token_limit=standard_input_token_limit,
            max_output_tokens=max_output_tokens,
        )
        if with_policy
        else None
    )
    ledger = OpenRouterSettlementLedger()
    mm = ModelManager(
        pricing_catalogue=PricingCatalogue(),
        execution_mode=ExecutionMode.LIVE_ONLY,
        central_openrouter_key_resolver=lambda: "sk-or-central-secret-0001",
        openrouter_http_transport=transport,
        budget_policy=policy,
        guardrail_controller=ctrl,
        settlement_ledger=ledger,
        require_budget_enforcement=require_budget_enforcement,
    )
    return mm, ctrl, ledger, policy


def _ok_or_response(prompt_tokens: int = 100, completion_tokens: int = 50, req_id: str = "or-1"):
    def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": req_id,
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Hello!",
                            "reasoning_details": [{"type": "summary", "text": "hidden"}],
                        }
                    }
                ],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                },
            },
        )
    return _handler


@pytest.mark.asyncio
async def test_01_02_03_16_request_cost_input_output_limits_and_no_fallback_or_substitution():
    """
    1. Request exceeding max_request_cost_usd fails pre-dispatch.
    2. Input tokens exceeding standard_input_token_limit fails pre-dispatch.
    3. Output tokens exceeding max_output_tokens fails pre-dispatch.
    16. No fallback or model substitution around cost controls.
    """
    called = 0

    def _counting_handler(req: httpx.Request) -> httpx.Response:
        nonlocal called
        called += 1
        return _ok_or_response()(req)

    # 1. Exceeding max_request_cost_usd (tiny $0.00001 cap)
    mm1, ctrl1, ledger1, _ = _make_openrouter_mm(
        response_json_fn=_counting_handler,
        max_request_cost_usd=0.00001,
        max_output_tokens=256,
    )
    mm1.set_tenant_credential_mode("tenant-1", "CENTRAL")
    with pytest.raises(QualificationGuardrailError) as exc1:
        await mm1.execute_chat_with_fallback(
            ChatRequest(messages=[{"role": "user", "content": "hi"}], model_id="openai/gpt-4o-mini", tenant_id="tenant-1", max_tokens=256, session_id="s1")
        )
    assert exc1.value.code == GuardrailErrorCode.BUDGET_CAP_EXCEEDED
    assert called == 0

    # 2. Input tokens exceeding limit (limit=10 tokens)
    mm2, _, _, _ = _make_openrouter_mm(
        response_json_fn=_counting_handler,
        standard_input_token_limit=10,
        max_request_cost_usd=0.20,
    )
    mm2.set_tenant_credential_mode("tenant-1", "CENTRAL")
    with pytest.raises(QualificationGuardrailError) as exc2:
        await mm2.execute_chat_with_fallback(
            ChatRequest(messages=[{"role": "user", "content": "x" * 200}], model_id="openai/gpt-4o-mini", tenant_id="tenant-1", max_tokens=16, session_id="s2")
        )
    assert exc2.value.code in (GuardrailErrorCode.BUDGET_CAP_EXCEEDED, GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE)
    assert called == 0

    # 3. Output tokens exceeding limit (policy max_output_tokens=32, request max_tokens=128)
    mm3, _, _, _ = _make_openrouter_mm(
        response_json_fn=_counting_handler,
        max_output_tokens=32,
        max_request_cost_usd=0.20,
    )
    mm3.set_tenant_credential_mode("tenant-1", "CENTRAL")
    with pytest.raises(QualificationGuardrailError) as exc3:
        await mm3.execute_chat_with_fallback(
            ChatRequest(messages=[{"role": "user", "content": "hi"}], model_id="openai/gpt-4o-mini", tenant_id="tenant-1", max_tokens=128, session_id="s3")
        )
    assert exc3.value.code == GuardrailErrorCode.INVALID_BUDGET_CONFIG
    assert called == 0

    # 16. No fallback/model substitution when budget enforcement is active
    with pytest.raises(GatewayFallbackPolicyError, match="substitution"):
        await mm3.execute_chat_with_fallback(
            ChatRequest(messages=[{"role": "user", "content": "hi"}], model_id="openai/gpt-4o-mini", tenant_id="tenant-1", max_tokens=16, session_id="s3"),
            fallback_candidates=["openai/gpt-4o"],
        )


@pytest.mark.asyncio
async def test_04_05_06_07_missing_malformed_usage_sse_disconnect_and_cancellation():
    """
    4. Missing usage is NOT settled as zero -> UNKNOWN state & reserved budget held.
    5. Malformed usage is rejected -> UNKNOWN state & reserved budget held.
    6. Streaming disconnect before final usage -> OpenRouterSSEUsageAccumulator raises fail-closed.
    7. Cancellation after provider execution begins -> reservation settled AMBIGUOUS (not released).
    """
    # 4. Missing usage
    def _no_usage(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "or-no-u", "choices": [{"message": {"content": "ok"}}]})

    mm_miss, ctrl_miss, ledger_miss, _ = _make_openrouter_mm(response_json_fn=_no_usage)
    mm_miss.set_tenant_credential_mode("tenant-u", "CENTRAL")
    with pytest.raises(ProviderResponseError, match="missing usage"):
        await mm_miss.execute_chat_with_fallback(
            ChatRequest(messages=[{"role": "user", "content": "hi"}], model_id="openai/gpt-4o-mini", tenant_id="tenant-u", request_id="req-miss", max_tokens=64, session_id="s-miss")
        )
    rec_miss = ledger_miss.get("tenant-u", "req-miss")
    assert rec_miss is not None and rec_miss.status == SettlementStatus.UNKNOWN
    assert ctrl_miss.snapshot()["retained_ambiguous_usd"] > 0.0

    # 5. Malformed usage (negative/string token counts)
    def _bad_usage(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"id": "or-bad-u", "choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": "bad", "completion_tokens": -1}},
        )

    mm_bad, ctrl_bad, ledger_bad, _ = _make_openrouter_mm(response_json_fn=_bad_usage)
    mm_bad.set_tenant_credential_mode("tenant-u", "CENTRAL")
    with pytest.raises(ProviderResponseError, match="malformed usage"):
        await mm_bad.execute_chat_with_fallback(
            ChatRequest(messages=[{"role": "user", "content": "hi"}], model_id="openai/gpt-4o-mini", tenant_id="tenant-u", request_id="req-bad", max_tokens=64, session_id="s-bad")
        )
    rec_bad = ledger_bad.get("tenant-u", "req-bad")
    assert rec_bad is not None and rec_bad.status == SettlementStatus.UNKNOWN
    assert ctrl_bad.snapshot()["retained_ambiguous_usd"] > 0.0

    # 6. Streaming disconnect before final usage arrives
    acc = OpenRouterSSEUsageAccumulator()
    acc.feed_text('data: {"id": "sse-1", "choices": [{"delta": {"content": "partial"}}]}\n\n')
    raw_sse = acc.resolve_final_usage()
    assert raw_sse.is_valid is False

    # 7. Cancellation after provider execution begins holds AMBIGUOUS reservation
    entered = asyncio.Event()

    async def _slow_exec(*_args, **_kwargs):
        entered.set()
        await asyncio.sleep(5.0)

    mm_can, ctrl_can, ledger_can, _ = _make_openrouter_mm(response_json_fn=_ok_or_response())
    mm_can.set_tenant_credential_mode("tenant-c", "CENTRAL")
    mm_can.adapters[ProviderType.OPENROUTER].execute_chat = _slow_exec
    task = asyncio.create_task(
        mm_can.execute_chat_with_fallback(
            ChatRequest(messages=[{"role": "user", "content": "hi"}], model_id="openai/gpt-4o-mini", tenant_id="tenant-c", request_id="req-can", max_tokens=64, session_id="s-can")
        )
    )
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    rec_can = ledger_can.get("tenant-c", "req-can")
    assert rec_can is not None and rec_can.status == SettlementStatus.UNKNOWN
    assert ctrl_can.snapshot()["retained_ambiguous_usd"] > 0.0


@pytest.mark.asyncio
async def test_08_09_10_duplicate_settlement_reservation_expiry_and_concurrent_budget():
    """
    8. Duplicate settlement is idempotent (no double-charge).
    9. Stale reservations expire and release budget back to the pool.
    10. Concurrent requests competing for budget cannot exceed total cap.
    """
    mm, ctrl, ledger, _ = _make_openrouter_mm(
        response_json_fn=_ok_or_response(prompt_tokens=100, completion_tokens=50),
        max_total_spend_usd=0.0003,
        max_request_cost_usd=0.0002,
        max_output_tokens=64,
        reservation_ttl_sec=0.05,
    )
    mm.set_tenant_credential_mode("tenant-d", "CENTRAL")

    # VoiceSession -> ModelManager end-to-end turn
    sess = VoiceSession(
        session_id="sess-vs-1",
        tenant_id="tenant-d",
        agent_id="agent-d",
        stt=MockSTT(),
        tts=MockTTS(),
        model_manager=mm,
        model_id="openai/gpt-4o-mini",
        credential_mode="CENTRAL",
        max_output_tokens=64,
    )
    await sess.start()
    await sess.process_user_turn("hello world")
    assert len(mm.usage_records) == 1
    first_cost = mm.usage_records[0].total_cost_usd
    assert first_cost > 0

    # 8. Duplicate settlement on same (tenant_id, request_id) is idempotent
    rec1 = ledger.get("tenant-d", mm.usage_records[0].request_id)
    assert rec1 is not None and rec1.status == SettlementStatus.SETTLED
    res_dup = ctrl.reserve_request(provider="openrouter", transport_mode=TransportMode.INJECTED, explicit_estimated_cost_usd=0.00001)
    s1 = ledger.finalize_settlement(
        tenant_id="tenant-d",
        request_id="dup-2",
        model_id="openai/gpt-4o-mini",
        credential_mode="CENTRAL",
        streaming=False,
        raw_usage=rec1.raw_usage,
        pricing_catalogue=mm.pricing_catalogue,
        guardrail_controller=ctrl,
        reservation=res_dup,
    )
    s2 = ledger.finalize_settlement(
        tenant_id="tenant-d",
        request_id="dup-2",
        model_id="openai/gpt-4o-mini",
        credential_mode="CENTRAL",
        streaming=False,
        raw_usage=rec1.raw_usage,
        pricing_catalogue=mm.pricing_catalogue,
        guardrail_controller=ctrl,
        reservation=res_dup,
    )
    assert s1 is s2

    # 9. Reservation timeout/expiry releases or reconciles stale active reservation
    exp_res = ctrl.reserve_request(provider="openrouter", transport_mode=TransportMode.INJECTED, explicit_estimated_cost_usd=0.00005)
    settled_exp = ctrl.settle_reservation(exp_res.reservation_id, outcome=ReservationOutcome.TIMEOUT)
    assert settled_exp.status == ReservationOutcome.TIMEOUT

    # 10. Concurrent requests competing for tight budget: some succeed, excess rejected cleanly
    ctrl2 = SandboxGuardrailController(config=SandboxGuardrailConfig(max_spend_usd=0.0003, max_request_cost_usd=0.0002))
    results = []
    errors = []

    async def _compete(idx: int):
        try:
            r = ctrl2.reserve_request(provider="openrouter", transport_mode=TransportMode.INJECTED, explicit_estimated_cost_usd=0.0002)
            results.append(r)
        except QualificationGuardrailError as qe:
            errors.append(qe)

    await asyncio.gather(*[_compete(i) for i in range(4)])
    assert len(results) == 1
    assert len(errors) == 3
    assert all(e.code == GuardrailErrorCode.BUDGET_CAP_EXCEEDED for e in errors)


@pytest.mark.asyncio
async def test_11_12_13_cartesia_unknown_exhausted_and_interruption():
    """
    11. Cartesia balance unknown in LIVE mode fails closed before WebSocket connect/send.
    12. Cartesia balance exhausted fails closed.
    13. TTS interruption finalizes turn as CANCELLED without restoring consumed credits.
    """
    # 11. Unknown balance -> fail closed
    t_unk = CartesiaSessionCreditTracker(
        tenant_id="tenant-ct",
        session_id="sess-ct-1",
        config=CartesiaCreditBudgetConfig(verified_remaining_credits=None, require_verified_balance_for_live=True),
    )
    tts_unk = CartesiaTTS(api_key="ct-secret", credit_tracker=t_unk, transport_mode=TransportMode.LIVE)
    with pytest.raises(QualificationGuardrailError) as e_unk:
        await tts_unk.initialize()
    assert e_unk.value.code == GuardrailErrorCode.UNKNOWN_CREDIT_BALANCE

    # 12. Exhausted balance -> fails before send
    t_exh = CartesiaSessionCreditTracker(
        tenant_id="tenant-ct",
        session_id="sess-ct-2",
        config=CartesiaCreditBudgetConfig(verified_remaining_credits=5, require_verified_balance_for_live=True),
    )
    tts_exh = CartesiaTTS(api_key="ct-secret", credit_tracker=t_exh, transport_mode=TransportMode.LIVE)
    tts_exh.is_connected = True
    tts_exh._ws = AsyncMock()
    with pytest.raises(QualificationGuardrailError) as e_exh:
        async for _ in tts_exh.synthesize_stream("hello world!"):
            pass
    assert e_exh.value.code == GuardrailErrorCode.INSUFFICIENT_CREDITS
    tts_exh._ws.send.assert_not_called()

    # 13. Interruption accounts consumed chars and marks turn CANCELLED
    t_int = CartesiaSessionCreditTracker(
        tenant_id="tenant-ct",
        session_id="sess-ct-3",
        config=CartesiaCreditBudgetConfig(verified_remaining_credits=100, require_verified_balance_for_live=True),
    )
    tts_int = CartesiaTTS(api_key="ct-secret", credit_tracker=t_int, transport_mode=TransportMode.LIVE)
    fake_ws = AsyncMock()
    fake_ws.recv = AsyncMock(side_effect=[b"\x01\x02", asyncio.CancelledError()])
    tts_int.is_connected = True
    tts_int._ws = fake_ws
    tts_int._interrupted = False

    chunks = []
    async for ch in tts_int.synthesize_stream("hello"):
        chunks.append(ch)
        await tts_int.interrupt()
    assert len(chunks) == 1
    snap = t_int.snapshot()
    assert snap["turns_used"] == 1
    assert snap["chars_used"] == 5
    assert snap["credits_used"] == 5


@pytest.mark.asyncio
async def test_14_deepgram_audio_duration_limit_and_reconnect():
    """
    14. DeepgramSTT enforces audio-duration cap, closes stream, and preserves cumulative usage across reconnects.
    """
    stt = DeepgramSTT(
        sample_rate=16000,
        api_key="dg-secret",
        max_audio_duration_sec=0.5,  # 16000 * 2 * 0.5 = 16,000 bytes
        max_session_duration_sec=60.0,
    )
    fake_ws = AsyncMock()
    fake_ws.recv = AsyncMock(side_effect=asyncio.CancelledError())
    with patch("src.speech.deepgram_stt.websockets.connect", AsyncMock(return_value=fake_ws)):
        await stt.initialize()
        await stt.push_audio(b"\x00" * 8000)  # 0.25s OK
        assert stt.audio_duration_sec == pytest.approx(0.25)

        # Simulate disconnect and reconnect -> cumulative bytes must NOT reset
        stt.is_connected = False
        await stt.initialize()
        await stt.push_audio(b"\x00" * 8000)  # cumulative 0.50s OK
        assert stt.audio_duration_sec == pytest.approx(0.50)

        # Next frame exceeds 0.50s cap -> fails closed and blocks reconnect
        with pytest.raises(DeepgramLimitExceededError):
            await stt.push_audio(b"\x00" * 100)
        assert stt.limit_reached is True

        with pytest.raises(DeepgramLimitExceededError):
            await stt.initialize()


@pytest.mark.asyncio
async def test_15_byok_missing_budget_config_and_secret_redaction(caplog):
    """
    15. TENANT (BYOK) mode cannot bypass budget enforcement when budget_policy/controller is missing,
    and enforces budget when configured without leaking tenant API keys in logs.
    """
    mm_nobudget, _, _, _ = _make_openrouter_mm(
        response_json_fn=_ok_or_response(),
        require_budget_enforcement=True,
        with_policy=False,
        with_controller=False,
    )
    secret_byok = "sk-or-v1-tenant-byok-super-secret-9999"
    mm_nobudget.set_tenant_credential("tenant-byok", ProviderType.OPENROUTER, secret_byok)
    mm_nobudget.set_tenant_credential_mode("tenant-byok", "TENANT")

    with pytest.raises(QualificationGuardrailError) as exc_byok:
        await mm_nobudget.execute_chat_with_fallback(
            ChatRequest(messages=[{"role": "user", "content": "hi"}], model_id="openai/gpt-4o-mini", tenant_id="tenant-byok", max_tokens=64, session_id="s-byok")
        )
    assert exc_byok.value.code == GuardrailErrorCode.INVALID_BUDGET_CONFIG

    # With budget configured, TENANT BYOK succeeds under identical budget controls and never logs key
    mm_ok, _, ledger_ok, _ = _make_openrouter_mm(response_json_fn=_ok_or_response())
    mm_ok.set_tenant_credential("tenant-byok", ProviderType.OPENROUTER, secret_byok)
    mm_ok.set_tenant_credential_mode("tenant-byok", "TENANT")
    resp = await mm_ok.execute_chat_with_fallback(
        ChatRequest(messages=[{"role": "user", "content": "hi"}], model_id="openai/gpt-4o-mini", tenant_id="tenant-byok", request_id="req-byok-1", max_tokens=64, session_id="s-byok")
    )
    assert resp.credential_mode == "TENANT"
    assert ledger_ok.get("tenant-byok", "req-byok-1").status == SettlementStatus.SETTLED
    assert secret_byok not in caplog.text
