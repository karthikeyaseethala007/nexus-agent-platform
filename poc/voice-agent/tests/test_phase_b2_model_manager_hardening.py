"""
Offline regression tests for Phase B Priority 2A:
- OpenRouterAdapter bounded retries (429 Retry-After, 5xx exponential backoff, retry exhaustion,
  permanent 4xx no-retry, timeout, cancellation, client cleanup)
- ModelManager.execute_stream budget reservation, settlement, failure, and early-close cleanup
"""

from __future__ import annotations

import asyncio
import json
import re

import httpx
import pytest

from src.core.model_adapters import OpenRouterAdapter
from src.core.model_manager import (
    ChatRequest,
    ExecutionMode,
    ModelLifecycle,
    ModelManager,
    ModelMetadata,
    ModelPricing,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderType,
)
from src.core.pricing_catalogue import PricingCatalogue
from src.voice_engine.openrouter_accounting import (
    OpenRouterBudgetPolicy,
    OpenRouterSettlementLedger,
)
from src.voice_engine.qualification_guardrails import (
    SandboxGuardrailConfig,
    SandboxGuardrailController,
)


def _model_meta() -> ModelMetadata:
    return ModelMetadata(
        model_id="openai/gpt-4o-mini",
        provider=ProviderType.OPENROUTER,
        display_name="GPT-4o Mini",
        lifecycle=ModelLifecycle.ACTIVE,
        context_window=128000,
        max_output_tokens=16384,
        pricing=ModelPricing(input_usd_per_m=0.15, cached_input_usd_per_m=0.075, output_usd_per_m=0.60),
        supports_streaming=True,
        supports_tools=True,
        is_voice_certified=True,
    )


def _chat_request(*, request_id: str | None = "req-2a-1", max_tokens: int = 64) -> ChatRequest:
    return ChatRequest(
        tenant_id="tenant-alpha",
        model_id="openai/gpt-4o-mini",
        messages=[{"role": "user", "content": "hello"}],
        max_tokens=max_tokens,
        request_id=request_id,
        credential_mode="CENTRAL",
    )


def _ok_chat_payload() -> dict:
    return {
        "id": "chatcmpl-1",
        "model": "openai/gpt-4o-mini",
        "choices": [{"message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


@pytest.mark.asyncio
async def test_openrouter_retries_429_with_retry_after_and_5xx_backoff(monkeypatch):
    sleeps = []

    async def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    monkeypatch.setattr("src.core.model_adapters.asyncio.sleep", _fake_sleep)

    attempts = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "0.15"}, json={"error": {"message": "rate limited"}})
        if attempts == 2:
            return httpx.Response(503, json={"error": {"message": "upstream unavailable"}})
        return httpx.Response(200, json=_ok_chat_payload())

    adapter = OpenRouterAdapter(
        http_transport=httpx.MockTransport(_handler),
        max_retries=2,
        retry_base_delay_sec=0.2,
        max_retry_delay_sec=1.0,
    )
    resp = await adapter.execute_chat(_chat_request(), _model_meta(), "sk-or-test-key")
    assert resp.content == "hi"
    assert attempts == 3
    assert sleeps == [0.15, 0.4]  # attempt 0 uses Retry-After=0.15; attempt 1 uses 0.2 * (2**1) = 0.4


@pytest.mark.asyncio
async def test_openrouter_retry_exhaustion_and_permanent_4xx_no_retry(monkeypatch):
    sleeps = []

    async def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    monkeypatch.setattr("src.core.model_adapters.asyncio.sleep", _fake_sleep)

    # 1. 429 exhaustion -> 3 attempts (1 + 2 retries), bounded Retry-After capped to max_retry_delay_sec
    count_429 = 0

    def _always_429(request: httpx.Request) -> httpx.Response:
        nonlocal count_429
        count_429 += 1
        return httpx.Response(429, headers={"Retry-After": "999"}, json={"error": {"message": "busy"}})

    adapter_429 = OpenRouterAdapter(
        http_transport=httpx.MockTransport(_always_429),
        max_retries=2,
        retry_base_delay_sec=0.1,
        max_retry_delay_sec=0.5,
    )
    with pytest.raises(ProviderRateLimitError):
        await adapter_429.execute_chat(_chat_request(), _model_meta(), "sk-or-test-key")
    assert count_429 == 3
    assert sleeps == [0.5, 0.5]

    # 2. Permanent 400 -> 1 attempt only, no sleep
    sleeps.clear()
    count_400 = 0

    def _always_400(request: httpx.Request) -> httpx.Response:
        nonlocal count_400
        count_400 += 1
        return httpx.Response(400, json={"error": {"message": "bad request"}})

    adapter_400 = OpenRouterAdapter(
        http_transport=httpx.MockTransport(_always_400),
        max_retries=2,
        retry_base_delay_sec=0.1,
        max_retry_delay_sec=0.5,
    )
    with pytest.raises(ProviderResponseError):
        await adapter_400.execute_chat(_chat_request(), _model_meta(), "sk-or-test-key")
    assert count_400 == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_openrouter_timeout_and_cancellation():
    def _timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    adapter = OpenRouterAdapter(http_transport=httpx.MockTransport(_timeout_handler), max_retries=2)
    with pytest.raises(ProviderTimeoutError):
        await adapter.execute_chat(_chat_request(), _model_meta(), "sk-or-test-key")

    def _cancel_handler(request: httpx.Request) -> httpx.Response:
        raise asyncio.CancelledError()

    adapter_cancel = OpenRouterAdapter(http_transport=httpx.MockTransport(_cancel_handler), max_retries=2)
    with pytest.raises(asyncio.CancelledError):
        await adapter_cancel.execute_chat(_chat_request(), _model_meta(), "sk-or-test-key")


class _MockBudgetPersistence:
    def __init__(self) -> None:
        self.reservations = []
        self.settlements = []

    def get_central_openrouter_credential(self, **_kwargs) -> str:
        return "sk-or-central-test-key"

    def create_openrouter_budget_reservation(self, **kwargs) -> None:
        self.reservations.append(kwargs)

    def settle_openrouter_budget_reservation(self, **kwargs) -> None:
        self.settlements.append(kwargs)


def _build_budget_manager(transport: httpx.MockTransport):
    persistence = _MockBudgetPersistence()
    ctrl = SandboxGuardrailController(
        config=SandboxGuardrailConfig(max_spend_usd=5.0, max_request_cost_usd=0.25, max_requests=20, max_prompts=20)
    )
    policy = OpenRouterBudgetPolicy(max_request_cost_usd=0.25, max_output_tokens=64)
    ledger = OpenRouterSettlementLedger()
    pricing = PricingCatalogue()
    mm = ModelManager(
        execution_mode=ExecutionMode.LIVE_ONLY,
        persistence=persistence,
        budget_policy=policy,
        guardrail_controller=ctrl,
        settlement_ledger=ledger,
        pricing_catalogue=pricing,
        require_budget_enforcement=True,
    )
    mm.register_model(_model_meta())
    mm.register_adapter(
        ProviderType.OPENROUTER,
        OpenRouterAdapter(
            http_transport=transport,
            max_retries=1,
            retry_base_delay_sec=0.0,
            max_retry_delay_sec=0.0,
        ),
    )
    return mm, persistence, ctrl, ledger


@pytest.mark.asyncio
async def test_execute_stream_settles_budget_on_success_and_no_double_charge():
    sse_lines = [
        f"data: {json.dumps({'choices': [{'delta': {'content': 'Hello '}}]})}\n\n",
        f"data: {json.dumps({'choices': [{'delta': {'content': 'world'}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}})}\n\n",
        "data: [DONE]\n\n",
    ]
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, content="".join(sse_lines).encode("utf-8"))
    )
    mm, persistence, ctrl, _ = _build_budget_manager(transport)
    chunks = []
    async for ch in mm.execute_stream(_chat_request(request_id="stream-ok-1")):
        chunks.append(ch)

    assert "".join(c.delta_text for c in chunks) == "Hello world"
    assert len(persistence.reservations) == 1
    assert len(persistence.settlements) == 1
    assert persistence.settlements[0]["target_status"] == "SETTLED"
    snap = ctrl.snapshot()
    assert snap["estimated_reserved_usd"] == pytest.approx(0.0, abs=1e-9)
    assert snap["confirmed_provider_spend_usd"] > 0.0


@pytest.mark.asyncio
async def test_execute_stream_reconciles_unknown_on_failure_and_early_close():
    # 1. Mid-stream malformed SSE failure -> UNKNOWN, reservation released
    bad_sse = "data: {not-valid-json\n\n"
    mm_err, pers_err, ctrl_err, _ = _build_budget_manager(
        httpx.MockTransport(lambda req: httpx.Response(200, content=bad_sse.encode("utf-8")))
    )
    with pytest.raises(ProviderResponseError):
        async for _ in mm_err.execute_stream(_chat_request(request_id="stream-err-1")):
            pass
    assert len(pers_err.reservations) == 1
    assert len(pers_err.settlements) == 1
    assert pers_err.settlements[0]["target_status"] == "UNKNOWN"
    assert ctrl_err.snapshot()["estimated_reserved_usd"] == pytest.approx(0.0, abs=1e-9)
    assert ctrl_err.snapshot()["retained_ambiguous_usd"] > 0.0

    # 2. Early consumer close (aclose) -> UNKNOWN, reservation released
    good_sse = (
        f"data: {json.dumps({'choices': [{'delta': {'content': 'part1'}}]})}\n\n"
        f"data: {json.dumps({'choices': [{'delta': {'content': 'part2'}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}})}\n\n"
        "data: [DONE]\n\n"
    )
    mm_cancel, pers_cancel, ctrl_cancel, _ = _build_budget_manager(
        httpx.MockTransport(lambda req: httpx.Response(200, content=good_sse.encode("utf-8")))
    )
    agen = mm_cancel.execute_stream(_chat_request(request_id="stream-cancel-1"))
    first = await agen.__anext__()
    assert first.delta_text == "part1"
    await agen.aclose()
    assert len(pers_cancel.reservations) == 1
    assert len(pers_cancel.settlements) == 1
    assert pers_cancel.settlements[0]["target_status"] == "UNKNOWN"
    assert ctrl_cancel.snapshot()["estimated_reserved_usd"] == pytest.approx(0.0, abs=1e-9)
    assert ctrl_cancel.snapshot()["retained_ambiguous_usd"] > 0.0


@pytest.mark.asyncio
async def test_pre_dispatch_persistence_failure_releases_in_memory_reservation():
    class _FailingReservationPersistence(_MockBudgetPersistence):
        def create_openrouter_budget_reservation(self, **kwargs) -> None:
            raise RuntimeError("db spend cap exceeded")

    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=_ok_chat_payload()))
    mm_chat, _, ctrl_chat, ledger_chat = _build_budget_manager(transport)
    mm_chat.persistence = _FailingReservationPersistence()

    with pytest.raises(RuntimeError, match="db spend cap exceeded"):
        await mm_chat.execute_chat_with_fallback(_chat_request(request_id="pre-fail-chat"))
    assert ctrl_chat.snapshot()["estimated_reserved_usd"] == pytest.approx(0.0, abs=1e-9)
    assert len(ledger_chat._records) == 1

    mm_stream, _, ctrl_stream, ledger_stream = _build_budget_manager(transport)
    mm_stream.persistence = _FailingReservationPersistence()
    with pytest.raises(RuntimeError, match="db spend cap exceeded"):
        async for _ in mm_stream.execute_stream(_chat_request(request_id="pre-fail-stream")):
            pass
    assert ctrl_stream.snapshot()["estimated_reserved_usd"] == pytest.approx(0.0, abs=1e-9)
    assert len(ledger_stream._records) == 1


@pytest.mark.asyncio
async def test_unknown_pricing_never_persists_settled_zero_cost():
    class _DisappearingPricingCatalogue(PricingCatalogue):
        def __init__(self):
            super().__init__()
            self._calls = 0

        def get_pricing(self, *args, **kwargs):
            self._calls += 1
            if self._calls == 1:
                return super().get_pricing(*args, **kwargs)
            return None

    # Pre-dispatch estimation succeeds, then missing pricing at settlement causes UNKNOWN (confirmed_cost_usd=None)
    chat_transport = httpx.MockTransport(lambda req: httpx.Response(200, json=_ok_chat_payload()))
    mm_chat, pers_chat, _, _ = _build_budget_manager(chat_transport)
    mm_chat.pricing_catalogue = _DisappearingPricingCatalogue()

    with pytest.raises(ValueError, match="No pricing metadata registered"):
        await mm_chat.execute_chat_with_fallback(_chat_request(request_id="unknown-price-chat"))
    assert len(pers_chat.settlements) == 1
    assert pers_chat.settlements[0]["target_status"] == "UNKNOWN"
    assert pers_chat.settlements[0]["confirmed_cost_usd"] is None

    sse_lines = [
        f"data: {json.dumps({'choices': [{'delta': {'content': 'hi'}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}})}\n\n",
        "data: [DONE]\n\n",
    ]
    stream_transport = httpx.MockTransport(lambda req: httpx.Response(200, content="".join(sse_lines).encode("utf-8")))
    mm_stream, pers_stream, _, _ = _build_budget_manager(stream_transport)
    mm_stream.pricing_catalogue = _DisappearingPricingCatalogue()

    async for _ in mm_stream.execute_stream(_chat_request(request_id="unknown-price-stream")):
        pass
    assert len(pers_stream.settlements) == 1
    assert pers_stream.settlements[0]["target_status"] == "UNKNOWN"
    assert pers_stream.settlements[0]["confirmed_cost_usd"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_req_id", [None, ""])
async def test_execute_stream_generates_uuid_request_id_for_none_and_empty(raw_req_id):
    sse_lines = [
        f"data: {json.dumps({'choices': [{'delta': {'content': 'ok'}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}})}\n\n",
        "data: [DONE]\n\n",
    ]
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content="".join(sse_lines).encode("utf-8")))
    mm, persistence, _, _ = _build_budget_manager(transport)

    chunks = [ch async for ch in mm.execute_stream(_chat_request(request_id=raw_req_id))]
    assert "".join(c.delta_text for c in chunks) == "ok"
    assert len(persistence.reservations) == 1
    assert len(persistence.settlements) == 1
    gen_id = persistence.reservations[0]["request_id"]
    assert re.fullmatch(r"req-[0-9a-f]{16}", gen_id)
    assert persistence.settlements[0]["request_id"] == gen_id
    assert persistence.settlements[0]["target_status"] == "SETTLED"
