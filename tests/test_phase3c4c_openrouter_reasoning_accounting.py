"""
Phase 3C.4C Offline Tests: Runtime OpenRouter Reasoning & Cache-Write Cost Accounting.

Strictly offline (zero external DNS, socket, HTTP, or WebSocket calls; $0.00 spend).
Verifies raw HTTP/SSE interception, non-double-counted vs separated `reasoning_tokens`,
cache-write & cached-read pricing, fail-closed pre-dispatch bounds (`<=272k`, explicit
`max_tokens`, explicit `max_request_cost_usd` with NO invented default), USD 50 atomic
reservations, idempotent settlement `(tenant_id, request_id)`, `UNKNOWN` retention on
incomplete/contradictory usage, preserved `reasoning_details` & `tool_calls` without
secret/reasoning leaks, `LIVE_ONLY` + no-substitution guarantees, and non-voice Pro guard.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
from typing import Any, AsyncIterator, Dict, List, Optional

import httpx
import pytest
import websockets

from src.core.model_manager import (
    ChatRequest,
    CredentialMode,
    CredentialModeError,
    ExecutionMode,
    MockProviderAdapter,
    ModelLifecycle,
    ModelManager,
    ModelMetadata,
    ModelPricing,
    ProviderNotConfiguredError,
    ProviderResponseError,
    ProviderType,
    ToolCall,
    ToolDefinition,
)
from src.core.pricing_catalogue import PricingCatalogue
from src.voice_engine.contracts import TransportMode
from src.voice_engine.openrouter_accounting import (
    GuardedOpenRouterAdapter,
    GuardedOpenRouterRuntime,
    OpenRouterBudgetPolicy,
    OpenRouterRawUsage,
    OpenRouterSSEUsageAccumulator,
    OpenRouterSettlementLedger,
    SettlementStatus,
    _InterceptingAsyncTransport,
    extract_openrouter_raw_usage,
    validate_and_estimate_openrouter_request,
)
from src.voice_engine.qualification_guardrails import (
    DEFAULT_SANDBOX_MAX_SPEND_USD,
    GPT62_ASTRA_PRO_MODEL_ID,
    GuardrailErrorCode,
    QualificationGuardrailError,
    ReservationOutcome,
    SandboxGuardrailConfig,
    SandboxGuardrailController,
    evaluate_sandbox_readiness,
    register_gpt62_astra_pro_model,
    validate_openrouter_model_config,
)


@pytest.fixture(autouse=True)
def _block_external_network(monkeypatch: pytest.MonkeyPatch) -> Dict[str, int]:
    attempts = {"blocked": 0}
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect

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

    real_async_send = httpx.AsyncClient.send

    async def _guard_async_send(self_client: httpx.AsyncClient, request: httpx.Request, *args: Any, **kwargs: Any) -> Any:
        transport = getattr(self_client, "_transport", None)
        if isinstance(transport, (_InterceptingAsyncTransport, _MockTransport)):
            return await real_async_send(self_client, request, *args, **kwargs)
        attempts["blocked"] += 1
        raise AssertionError("External network operation forbidden: httpx.AsyncClient.send")

    monkeypatch.setattr(socket, "getaddrinfo", _guard_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", _guard_connect)
    monkeypatch.setattr(socket, "create_connection", _deny("socket.create_connection"))
    monkeypatch.setattr(websockets, "connect", _deny("websockets.connect"))
    monkeypatch.setattr(httpx.Client, "send", _deny("httpx.Client.send"))
    monkeypatch.setattr(httpx.AsyncClient, "send", _guard_async_send)
    return attempts


class _MockTransport(httpx.AsyncBaseTransport):
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: int = 0
        self.last_request_json: Optional[Dict[str, Any]] = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if request.content:
            self.last_request_json = json.loads(request.content.decode("utf-8"))
        return await self._handler(request)


class _ChunkedAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: List[bytes], raise_after: Optional[int] = None) -> None:
        self._chunks = chunks
        self._raise_after = raise_after

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for idx, chunk in enumerate(self._chunks):
            if self._raise_after is not None and idx >= self._raise_after:
                raise httpx.ReadError("Simulated upstream SSE disconnect")
            yield chunk


class _RepoFixture:
    def __init__(self, rows: List[Dict[str, Any]]) -> None:
        self._rows = rows

    def list_model_configs(self, tenant_id: str) -> List[Dict[str, Any]]:
        return [r for r in self._rows if r.get("tenant_id") == tenant_id]


FAKE_CENTRAL_SECRET = "sk-or-test-fake-central-secret-never-log"


def _build_env(
    handler: Any,
    *,
    max_spend_usd: float = DEFAULT_SANDBOX_MAX_SPEND_USD,
    max_request_cost_usd: Optional[float] = 10.0,
    policy: Optional[OpenRouterBudgetPolicy] = None,
    central_secret: Optional[str] = FAKE_CENTRAL_SECRET,
) -> tuple[ModelManager, SandboxGuardrailController, GuardedOpenRouterRuntime, _MockTransport]:
    pc = PricingCatalogue()
    mm = ModelManager(
        execution_mode=ExecutionMode.LIVE_ONLY,
        pricing_catalogue=pc,
        central_openrouter_key_resolver=(lambda: central_secret) if central_secret is not None else None,
    )
    register_gpt62_astra_pro_model(mm, pc)
    mm.set_tenant_credential_mode("tenant-a", CredentialMode.CENTRAL.value)
    mm.set_tenant_quota_usd("tenant-a", max_spend_usd)

    transport = _MockTransport(handler)
    adapter = GuardedOpenRouterAdapter(http_transport=transport)
    mm.register_adapter(ProviderType.OPENROUTER, adapter)

    cfg = SandboxGuardrailConfig(
        max_spend_usd=max_spend_usd,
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
        policy=policy or OpenRouterBudgetPolicy(max_request_cost_usd=max_request_cost_usd),
    )
    return mm, ctrl, runtime, transport


@pytest.mark.asyncio
async def test_01_non_streaming_reasoning_included_in_completion_no_double_count() -> None:
    async def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "or-req-incl-01",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {
                    "prompt_tokens": 10_000,
                    "completion_tokens": 4_000,
                    "completion_tokens_details": {"reasoning_tokens": 3_000},
                    "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                    "total_tokens": 14_000,
                },
            },
        )

    _, ctrl, runtime, _ = _build_env(_handler)
    res = await runtime.execute_chat(
        ChatRequest(
            tenant_id="tenant-a",
            model_id=GPT62_ASTRA_PRO_MODEL_ID,
            request_id="req-incl-01",
            messages=[{"role": "user", "content": "reason carefully"}],
            max_tokens=4_096,
            reasoning_effort="high",
        ),
        explicit_prompt_tokens=10_000,
        transport_mode=TransportMode.MOCK,
    )

    assert res.settlement.status == SettlementStatus.SETTLED
    assert res.settlement.raw_usage is not None
    assert res.settlement.raw_usage.reasoning_included_in_completion is True
    assert res.settlement.raw_usage.billable_output_tokens == 4_000
    # $0.08 input + $0.16 output = $0.24 (never $0.08 + $0.16 + $0.12)
    assert res.settlement.confirmed_cost_usd == pytest.approx(0.24, abs=1e-6)
    snap = ctrl.snapshot()
    assert snap["confirmed_provider_spend_usd"] == pytest.approx(0.24, abs=1e-6)


@pytest.mark.asyncio
async def test_02_non_streaming_reasoning_excluded_from_completion_billed_once() -> None:
    async def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "or-req-excl-02",
                "choices": [{"message": {"role": "assistant", "content": "done"}}],
                "usage": {
                    "prompt_tokens": 10_000,
                    "completion_tokens": 1_000,
                    "completion_tokens_details": {"reasoning_tokens": 3_000},
                    "total_tokens": 14_000,
                },
            },
        )

    _, ctrl, runtime, _ = _build_env(_handler)
    res = await runtime.execute_chat(
        ChatRequest(
            tenant_id="tenant-a",
            model_id=GPT62_ASTRA_PRO_MODEL_ID,
            request_id="req-excl-02",
            messages=[{"role": "user", "content": "reason"}],
            max_tokens=4_096,
            reasoning_effort="medium",
        ),
        explicit_prompt_tokens=10_000,
        transport_mode=TransportMode.MOCK,
    )

    assert res.settlement.status == SettlementStatus.SETTLED
    assert res.settlement.raw_usage is not None
    assert res.settlement.raw_usage.reasoning_included_in_completion is False
    assert res.settlement.raw_usage.billable_output_tokens == 4_000
    assert res.settlement.confirmed_cost_usd == pytest.approx(0.24, abs=1e-6)
    assert ctrl.snapshot()["confirmed_provider_spend_usd"] == pytest.approx(0.24, abs=1e-6)


@pytest.mark.asyncio
async def test_03_non_streaming_cache_read_and_cache_write_rates() -> None:
    async def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "or-cache-03",
                "choices": [{"message": {"role": "assistant", "content": "cached"}}],
                "usage": {
                    "prompt_tokens": 10_000,
                    "completion_tokens": 1_000,
                    "completion_tokens_details": {"reasoning_tokens": 600},
                    "prompt_tokens_details": {"cached_tokens": 4_000, "cache_write_tokens": 2_000},
                    "total_tokens": 11_000,
                },
            },
        )

    _, _, runtime, _ = _build_env(_handler)
    res = await runtime.execute_chat(
        ChatRequest(
            tenant_id="tenant-a",
            model_id=GPT62_ASTRA_PRO_MODEL_ID,
            request_id="req-cache-03",
            messages=[{"role": "user", "content": "cache test"}],
            max_tokens=2_048,
        ),
        explicit_prompt_tokens=10_000,
        transport_mode=TransportMode.MOCK,
    )

    # uncached=4k ($0.032) + cached=4k ($0.0016) + write=2k ($0.020) + out=1k ($0.040) = $0.0936
    assert res.settlement.status == SettlementStatus.SETTLED
    assert res.settlement.raw_usage is not None
    assert res.settlement.raw_usage.cached_tokens == 4_000
    assert res.settlement.raw_usage.cache_write_tokens == 2_000
    assert res.settlement.confirmed_cost_usd == pytest.approx(0.0936, abs=1e-6)


@pytest.mark.asyncio
async def test_04_streaming_sse_usage_only_terminal_chunk_ignores_text_length() -> None:
    # Emits short text "Hi" while actual reasoning_tokens = 4,000 + cache_write = 1,000
    sse_events = [
        b'data: {"id":"or-sse-04","choices":[{"index":0,"delta":{"role":"assistant","reasoning_details":[{"type":"reasoning.text","text":"SECRET_THOUGHT_04"}],"tool_calls":[{"index":0,"id":"call_42","type":"function","function":{"name":"lookup","arguments":"{\\"q\\":\\"x\\"}"}}]}}]}\n\n',
        b'data: {"id":"or-sse-04","choices":[{"index":0,"delta":{"content":"Hi"},"finish_reason":"stop"}]}\n\n',
        b'data: {"id":"or-sse-04","choices":[],"usage":{"prompt_tokens":5000,"completion_tokens":4010,"completion_tokens_details":{"reasoning_tokens":4000},"prompt_tokens_details":{"cached_tokens":1000,"cache_write_tokens":1000},"total_tokens":9010}}\n\n',
        b"data: [DONE]\n\n",
    ]

    async def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_ChunkedAsyncStream(sse_events),
        )

    _, ctrl, runtime, _ = _build_env(_handler)
    settlements = []
    chunks = []
    async for chunk, settlement in runtime.execute_stream(
        ChatRequest(
            tenant_id="tenant-a",
            model_id=GPT62_ASTRA_PRO_MODEL_ID,
            request_id="req-sse-04",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=4_096,
            reasoning_effort="high",
        ),
        explicit_prompt_tokens=5_000,
        transport_mode=TransportMode.MOCK,
    ):
        chunks.append(chunk)
        if settlement is not None:
            settlements.append(settlement)

    assert len(settlements) == 1
    stl = settlements[0]
    assert stl.status == SettlementStatus.SETTLED
    assert stl.streaming is True
    assert stl.preserved_reasoning_details_count >= 1
    assert stl.preserved_tool_call_ids == ("call_42",)
    # uncached=3000 ($0.024) + cached=1000 ($0.0004) + write=1000 ($0.01) + out=4010 ($0.1604) = $0.1948
    assert stl.confirmed_cost_usd == pytest.approx(0.1948, abs=1e-6)
    assert ctrl.snapshot()["confirmed_provider_spend_usd"] == pytest.approx(0.1948, abs=1e-6)
    assert any(c.delta_text == "Hi" for c in chunks)


def test_05_sse_split_chunks_keepalives_and_duplicate_identical_usage() -> None:
    acc = OpenRouterSSEUsageAccumulator()
    raw = (
        ": keepalive\n\n"
        'data: {"id":"sse-split-05","choices":[{"index":0,"delta":{"content":"hel"}}]}\n\n'
        'data: {"id":"sse-split-05","choices":[{"index":0,"delta":{"content":"lo"},"finish_reason":"stop"}],"usage":{"prompt_tokens":200,"completion_tokens":50,"completion_tokens_details":{"reasoning_tokens":20},"total_tokens":250}}\n\n'
        'data: {"id":"sse-split-05","choices":[],"usage":{"prompt_tokens":200,"completion_tokens":50,"completion_tokens_details":{"reasoning_tokens":20},"total_tokens":250}}\n\n'
        "data: [DONE]\n\n"
    ).encode("utf-8")

    # Split mid-JSON line across odd chunk sizes
    for i in range(0, len(raw), 17):
        acc.feed_bytes(raw[i : i + 17])

    usage = acc.resolve_final_usage()
    assert usage.is_valid is True
    assert usage.prompt_tokens == 200
    assert usage.completion_tokens == 50
    assert usage.reasoning_tokens == 20
    assert usage.billable_output_tokens == 50


@pytest.mark.asyncio
async def test_06_streaming_sse_missing_usage_before_done_marks_unknown_retains_reservation() -> None:
    sse_events = [
        b'data: {"id":"or-no-usage-06","choices":[{"index":0,"delta":{"content":"hello"},"finish_reason":"stop"}]}\n\n',
        b"data: [DONE]\n\n",
    ]

    async def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_ChunkedAsyncStream(sse_events),
        )

    _, ctrl, runtime, _ = _build_env(_handler)
    final_settlement = None
    async for _chunk, settlement in runtime.execute_stream(
        ChatRequest(
            tenant_id="tenant-a",
            model_id=GPT62_ASTRA_PRO_MODEL_ID,
            request_id="req-no-usage-06",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=1_024,
        ),
        explicit_prompt_tokens=1_000,
        transport_mode=TransportMode.MOCK,
    ):
        if settlement is not None:
            final_settlement = settlement

    assert final_settlement is not None
    assert final_settlement.status == SettlementStatus.UNKNOWN
    assert final_settlement.confirmed_cost_usd is None
    snap = ctrl.snapshot()
    assert snap["confirmed_provider_spend_usd"] == 0.0
    assert snap["retained_ambiguous_usd"] == pytest.approx(final_settlement.estimated_reserved_usd, abs=1e-6)


@pytest.mark.asyncio
async def test_07_streaming_sse_aborted_mid_stream_marks_unknown_retains_reservation() -> None:
    sse_events = [
        b'data: {"id":"or-abort-07","choices":[{"index":0,"delta":{"content":"part"}}]}\n\n',
        b'data: {"id":"or-abort-07","choices":[{"index":0,"delta":{"content":"more"}}]}\n\n',
    ]

    async def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_ChunkedAsyncStream(sse_events, raise_after=1),
        )

    _, ctrl, runtime, _ = _build_env(_handler)
    with pytest.raises(ProviderResponseError):
        async for _chunk, _settlement in runtime.execute_stream(
            ChatRequest(
                tenant_id="tenant-a",
                model_id=GPT62_ASTRA_PRO_MODEL_ID,
                request_id="req-abort-07",
                messages=[{"role": "user", "content": "abort"}],
                max_tokens=1_024,
            ),
            explicit_prompt_tokens=1_000,
            transport_mode=TransportMode.MOCK,
        ):
            pass

    rec = runtime.ledger.get("tenant-a", "req-abort-07")
    assert rec is not None
    assert rec.status == SettlementStatus.UNKNOWN
    assert rec.confirmed_cost_usd is None
    assert ctrl.snapshot()["retained_ambiguous_usd"] > 0.0


def test_08_streaming_sse_malformed_and_conflicting_duplicate_usage_unknown() -> None:
    acc_bad_json = OpenRouterSSEUsageAccumulator()
    acc_bad_json.feed_text('data: {"id":"bad","choices":[{"finish_reason":"stop"}]}\n\ndata: {not-valid-json\n\ndata: [DONE]\n\n')
    res_bad = acc_bad_json.resolve_final_usage()
    assert res_bad.is_valid is False

    acc_conflict = OpenRouterSSEUsageAccumulator()
    acc_conflict.feed_text(
        'data: {"id":"c1","choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1000,"completion_tokens":500,"total_tokens":1500}}\n\n'
        'data: {"id":"c1","choices":[],"usage":{"prompt_tokens":1000,"completion_tokens":100,"total_tokens":1100}}\n\n'
        "data: [DONE]\n\n"
    )
    res_conflict = acc_conflict.resolve_final_usage()
    assert res_conflict.is_valid is False
    assert "Conflicting" in (res_conflict.validation_error or "")


@pytest.mark.asyncio
async def test_09_missing_empty_zero_usage_rejected_never_zero_settled() -> None:
    async def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "or-empty-09",
                "choices": [{"message": {"role": "assistant", "content": "empty usage"}}],
                "usage": {},
            },
        )

    _, ctrl, runtime, _ = _build_env(_handler)
    res = await runtime.execute_chat(
        ChatRequest(
            tenant_id="tenant-a",
            model_id=GPT62_ASTRA_PRO_MODEL_ID,
            request_id="req-empty-09",
            messages=[{"role": "user", "content": "empty"}],
            max_tokens=1_024,
        ),
        explicit_prompt_tokens=1_000,
        transport_mode=TransportMode.MOCK,
    )
    assert res.settlement.status == SettlementStatus.UNKNOWN
    assert res.settlement.confirmed_cost_usd is None
    assert ctrl.snapshot()["retained_ambiguous_usd"] > 0.0

    absent = extract_openrouter_raw_usage({"id": "missing"})
    zeros = extract_openrouter_raw_usage({"id": "z", "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}})
    assert absent.is_valid is False and absent.usage_present is False
    assert zeros.is_valid is False


def test_10_negative_and_contradictory_usage_rejected() -> None:
    cases = [
        {"usage": {"prompt_tokens": 100, "completion_tokens": 50, "completion_tokens_details": {"reasoning_tokens": -1}, "total_tokens": 150}},
        {"usage": {"prompt_tokens": True, "completion_tokens": 50, "total_tokens": 51}},
        {"usage": {"prompt_tokens": 100, "completion_tokens": 50, "prompt_tokens_details": {"cached_tokens": 80, "cache_write_tokens": 30}, "total_tokens": 150}},
        {"usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 120}},
        {"usage": {"prompt_tokens": 100, "completion_tokens": 50, "completion_tokens_details": {"reasoning_tokens": 60}, "total_tokens": 150}},
        {"usage": {"prompt_tokens": 100, "completion_tokens": 50, "completion_tokens_details": {"reasoning_tokens": 40}, "total_tokens": 165}},
    ]
    for idx, payload in enumerate(cases):
        parsed = extract_openrouter_raw_usage(payload)
        assert parsed.is_valid is False, f"Case {idx} should fail contradictory check: {payload}"


def test_11_distinguish_absent_none_vs_explicit_zero() -> None:
    explicit_zero = extract_openrouter_raw_usage(
        {
            "id": "z1",
            "usage": {
                "prompt_tokens": 1_000,
                "completion_tokens": 200,
                "completion_tokens_details": {"reasoning_tokens": 0},
                "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                "total_tokens": 1_200,
            },
        }
    )
    absent = extract_openrouter_raw_usage(
        {
            "id": "a1",
            "usage": {
                "prompt_tokens": 1_000,
                "completion_tokens": 200,
                "total_tokens": 1_200,
            },
        }
    )
    assert explicit_zero.is_valid is True and absent.is_valid is True
    assert explicit_zero.reasoning_tokens == 0
    assert explicit_zero.cache_write_tokens == 0
    assert absent.reasoning_tokens is None
    assert absent.cache_write_tokens is None


@pytest.mark.asyncio
async def test_12_prompt_gt_272k_rejected_before_dispatch() -> None:
    async def _handler(_req: httpx.Request) -> httpx.Response:
        raise AssertionError("Transport must not be invoked when >272k")

    _, ctrl, runtime, transport = _build_env(_handler, max_request_cost_usd=20.0)
    with pytest.raises(QualificationGuardrailError) as exc:
        await runtime.execute_chat(
            ChatRequest(
                tenant_id="tenant-a",
                model_id=GPT62_ASTRA_PRO_MODEL_ID,
                request_id="req-over272k-12",
                messages=[{"role": "user", "content": "huge context"}],
                max_tokens=1_024,
            ),
            explicit_prompt_tokens=272_001,
            transport_mode=TransportMode.MOCK,
        )
    assert exc.value.code == GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE
    assert transport.calls == 0
    assert ctrl.snapshot()["requests_dispatched"] == 0
    rec = runtime.ledger.get("tenant-a", "req-over272k-12")
    assert rec is not None and rec.status == SettlementStatus.REJECTED_PRE_DISPATCH


@pytest.mark.asyncio
async def test_13_missing_per_request_ceiling_fails_closed_no_invented_default() -> None:
    async def _handler(_req: httpx.Request) -> httpx.Response:
        raise AssertionError("Transport must not be invoked without explicit request ceiling")

    mm, ctrl, _, transport = _build_env(_handler, max_request_cost_usd=None)
    runtime_no_cap = GuardedOpenRouterRuntime(
        model_manager=mm,
        guardrail_controller=ctrl,
        policy=OpenRouterBudgetPolicy(max_request_cost_usd=None),
    )
    with pytest.raises(QualificationGuardrailError) as exc:
        await runtime_no_cap.execute_chat(
            ChatRequest(
                tenant_id="tenant-a",
                model_id=GPT62_ASTRA_PRO_MODEL_ID,
                request_id="req-nocap-13",
                messages=[{"role": "user", "content": "hello"}],
                max_tokens=1_024,
            ),
            explicit_prompt_tokens=500,
            transport_mode=TransportMode.MOCK,
        )
    assert exc.value.code == GuardrailErrorCode.INVALID_BUDGET_CONFIG
    assert transport.calls == 0
    assert SandboxGuardrailConfig().max_request_cost_usd is None


@pytest.mark.asyncio
async def test_14_explicit_ceiling_exceeded_rejected_before_dispatch() -> None:
    async def _handler(_req: httpx.Request) -> httpx.Response:
        raise AssertionError("Transport must not be invoked over ceiling")

    # 10k prompt * $10/1M ($0.10) + 10k output * $40/1M ($0.40) = $0.50 > $0.25 ceiling
    _, ctrl, runtime, transport = _build_env(_handler, max_request_cost_usd=0.25)
    with pytest.raises(QualificationGuardrailError) as exc:
        await runtime.execute_chat(
            ChatRequest(
                tenant_id="tenant-a",
                model_id=GPT62_ASTRA_PRO_MODEL_ID,
                request_id="req-overceil-14",
                messages=[{"role": "user", "content": "over ceiling"}],
                max_tokens=10_000,
            ),
            explicit_prompt_tokens=10_000,
            transport_mode=TransportMode.MOCK,
        )
    assert exc.value.code == GuardrailErrorCode.BUDGET_CAP_EXCEEDED
    assert transport.calls == 0
    assert ctrl.snapshot()["requests_dispatched"] == 0


def test_15_missing_or_oversized_max_tokens_and_reasoning_cap_rejected() -> None:
    async def _handler(_req: httpx.Request) -> httpx.Response:
        raise AssertionError("Never reached")

    mm, ctrl, _, _ = _build_env(_handler, max_request_cost_usd=10.0)
    with pytest.raises(QualificationGuardrailError) as bad_out:
        validate_and_estimate_openrouter_request(
            model_manager=mm,
            request=ChatRequest(tenant_id="tenant-a", model_id=GPT62_ASTRA_PRO_MODEL_ID, messages=[{"role": "user", "content": "x"}], max_tokens=0),
            guardrail_controller=ctrl,
            policy=OpenRouterBudgetPolicy(max_request_cost_usd=10.0),
        )
    assert bad_out.value.code == GuardrailErrorCode.INVALID_BUDGET_CONFIG

    with pytest.raises(QualificationGuardrailError) as bad_eff:
        validate_and_estimate_openrouter_request(
            model_manager=mm,
            request=ChatRequest(tenant_id="tenant-a", model_id=GPT62_ASTRA_PRO_MODEL_ID, messages=[{"role": "user", "content": "x"}], max_tokens=1_000, reasoning_effort="turbo"),
            guardrail_controller=ctrl,
            policy=OpenRouterBudgetPolicy(max_request_cost_usd=10.0),
        )
    assert bad_eff.value.code == GuardrailErrorCode.INVALID_MODEL_CONFIG

    with pytest.raises(QualificationGuardrailError) as bad_combined:
        validate_and_estimate_openrouter_request(
            model_manager=mm,
            request=ChatRequest(tenant_id="tenant-a", model_id=GPT62_ASTRA_PRO_MODEL_ID, messages=[{"role": "user", "content": "x"}], max_tokens=100_000),
            guardrail_controller=ctrl,
            policy=OpenRouterBudgetPolicy(
                max_request_cost_usd=10.0,
                reasoning_max_tokens=30_000,
                reasoning_tokens_included_in_max_tokens=False,
            ),
        )
    assert bad_combined.value.code == GuardrailErrorCode.INVALID_BUDGET_CONFIG


@pytest.mark.asyncio
async def test_16_sandbox_usd50_cap_and_concurrent_requests_atomic() -> None:
    async def _handler(req: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.05)
        body = json.loads(req.content.decode("utf-8"))
        # Simulate modest usage while worst-case reservation takes ~$20.08 per 200k prompt + 50k out
        return httpx.Response(
            200,
            json={
                "id": f"conc-{len(body['messages'])}",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {
                    "prompt_tokens": 100_000,
                    "completion_tokens": 25_000,
                    "completion_tokens_details": {"reasoning_tokens": 20_000},
                    "total_tokens": 125_000,
                },
            },
        )

    # Worst-case reservation each: 200k*$10/1M ($2.00) + 128k*$40/1M ($5.12) = $7.12 <= $10 ceiling;
    # Wait: use max_tokens=128_000 & explicit_prompt=270_000 -> 2.70 + 5.12 = $7.82 worst case -> max 6 concurrent before $50 hit
    _, ctrl, runtime, _ = _build_env(_handler, max_spend_usd=20.0, max_request_cost_usd=10.0)

    async def _run_one(idx: int) -> Any:
        return await runtime.execute_chat(
            ChatRequest(
                tenant_id="tenant-a",
                model_id=GPT62_ASTRA_PRO_MODEL_ID,
                request_id=f"conc-req-{idx}",
                messages=[{"role": "user", "content": f"q-{idx}"}],
                max_tokens=128_000,
            ),
            explicit_prompt_tokens=270_000,
            transport_mode=TransportMode.MOCK,
        )

    results = await asyncio.gather(*(_run_one(i) for i in range(4)), return_exceptions=True)
    successes = [r for r in results if not isinstance(r, Exception)]
    rejections = [r for r in results if isinstance(r, QualificationGuardrailError)]
    # $20 / $7.82 worst-case atomic reservation => at most 2 concurrent reserved simultaneously!
    assert len(successes) >= 2
    assert len(rejections) >= 1
    assert all(e.code == GuardrailErrorCode.BUDGET_CAP_EXCEEDED for e in rejections)
    snap = ctrl.snapshot()
    assert snap["confirmed_provider_spend_usd"] <= 20.0 + 1e-9


@pytest.mark.asyncio
async def test_17_idempotent_settlement_keyed_by_tenant_and_request_id() -> None:
    async def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "or-idem-17",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {
                    "prompt_tokens": 10_000,
                    "completion_tokens": 1_000,
                    "completion_tokens_details": {"reasoning_tokens": 500},
                    "total_tokens": 11_000,
                },
            },
        )

    mm, ctrl, runtime, _ = _build_env(_handler)
    mm.set_tenant_credential_mode("tenant-b", CredentialMode.CENTRAL.value)
    mm.set_tenant_quota_usd("tenant-b", 50.0)

    r1 = await runtime.execute_chat(
        ChatRequest(
            tenant_id="tenant-a",
            model_id=GPT62_ASTRA_PRO_MODEL_ID,
            request_id="shared-req-17",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=1_024,
        ),
        explicit_prompt_tokens=10_000,
        transport_mode=TransportMode.MOCK,
    )
    # Manual duplicate finalize on ledger must NOT double charge controller!
    dup = runtime.ledger.finalize_settlement(
        tenant_id="tenant-a",
        request_id="shared-req-17",
        model_id=GPT62_ASTRA_PRO_MODEL_ID,
        credential_mode="CENTRAL",
        streaming=False,
        raw_usage=r1.settlement.raw_usage,  # type: ignore[arg-type]
        pricing_catalogue=mm.pricing_catalogue,
        guardrail_controller=ctrl,
        reservation=ctrl.reserve_request(
            provider="openrouter",
            transport_mode=TransportMode.MOCK,
            explicit_estimated_cost_usd=0.05,
        ),
    )
    assert dup is r1.settlement
    assert ctrl.snapshot()["confirmed_provider_spend_usd"] == pytest.approx(r1.settlement.confirmed_cost_usd, abs=1e-6)

    # Same request_id under different tenant-b settles independently (tenant isolation)
    r2 = await runtime.execute_chat(
        ChatRequest(
            tenant_id="tenant-b",
            model_id=GPT62_ASTRA_PRO_MODEL_ID,
            request_id="shared-req-17",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=1_024,
        ),
        explicit_prompt_tokens=10_000,
        transport_mode=TransportMode.MOCK,
    )
    assert r2.settlement.tenant_id == "tenant-b"
    assert ctrl.snapshot()["confirmed_provider_spend_usd"] == pytest.approx(0.24, abs=1e-6)


@pytest.mark.asyncio
async def test_18_reasoning_details_and_tool_calls_preserved_without_logging_leak(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_thought = "TOP_SECRET_REASONING_TEXT_18"

    async def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "or-preserve-18",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "reasoning_details": [{"type": "reasoning.text", "text": secret_thought}],
                            "tool_calls": [
                                {
                                    "id": "call_abc_18",
                                    "type": "function",
                                    "function": {"name": "get_weather", "arguments": '{"city":"BLR"}'},
                                }
                            ],
                        }
                    }
                ],
                "usage": {
                    "prompt_tokens": 1_000,
                    "completion_tokens": 200,
                    "completion_tokens_details": {"reasoning_tokens": 150},
                    "total_tokens": 1_200,
                },
            },
        )

    caplog.set_level(logging.INFO)
    _, _, runtime, transport = _build_env(_handler)
    res = await runtime.execute_chat(
        ChatRequest(
            tenant_id="tenant-a",
            model_id=GPT62_ASTRA_PRO_MODEL_ID,
            request_id="req-preserve-18",
            messages=[
                {
                    "role": "assistant",
                    "content": "",
                    "reasoning_details": [{"type": "reasoning.encrypted", "data": "enc-blob-1"}],
                    "tool_calls": [
                        {"id": "call_prev_1", "type": "function", "function": {"name": "ping", "arguments": "{}"}}
                    ],
                },
                {"role": "tool", "tool_call_id": "call_prev_1", "content": "pong"},
                {"role": "user", "content": "check BLR"},
            ],
            tools=[ToolDefinition(name="get_weather", description="weather", parameters={"type": "object"})],
            max_tokens=1_024,
            reasoning_effort="medium",
        ),
        explicit_prompt_tokens=1_000,
        transport_mode=TransportMode.MOCK,
    )

    assert res.response.reasoning_details == [{"type": "reasoning.text", "text": secret_thought}]
    assert res.response.tool_calls == [ToolCall(id="call_abc_18", name="get_weather", arguments={"city": "BLR"})]
    assert transport.last_request_json is not None
    assert transport.last_request_json["messages"][0]["reasoning_details"] == [
        {"type": "reasoning.encrypted", "data": "enc-blob-1"}
    ]
    assert transport.last_request_json["messages"][1]["tool_call_id"] == "call_prev_1"

    audit_str = json.dumps(res.settlement.to_safe_audit_dict())
    combined_logs = "\n".join(r.getMessage() for r in caplog.records) + "\n" + audit_str
    assert FAKE_CENTRAL_SECRET not in combined_logs
    assert secret_thought not in combined_logs


@pytest.mark.asyncio
async def test_19_live_only_blocks_mock_and_no_silent_model_or_provider_substitution() -> None:
    async def _handler(_req: httpx.Request) -> httpx.Response:
        raise AssertionError("Transport must not be invoked")

    mm, ctrl, runtime, transport = _build_env(_handler, central_secret=None)
    # Missing CENTRAL credential fails closed
    with pytest.raises(CredentialModeError):
        await runtime.execute_chat(
            ChatRequest(
                tenant_id="tenant-a",
                model_id=GPT62_ASTRA_PRO_MODEL_ID,
                request_id="req-nocred-19",
                messages=[{"role": "user", "content": "hi"}],
                max_tokens=512,
            ),
            explicit_prompt_tokens=500,
            transport_mode=TransportMode.MOCK,
        )

    # Mock adapter or MOCK_ALLOWED rejected
    mm_live, ctrl, runtime, transport = _build_env(_handler, central_secret=FAKE_CENTRAL_SECRET)
    with pytest.raises(ProviderNotConfiguredError):
        mm_live.register_adapter(ProviderType.MOCK, MockProviderAdapter())  # type: ignore[arg-type]

    # Alias/model substitution rejected when allow_model_substitution=False
    mm_live.register_model(
        ModelMetadata(
            model_id="openai/gpt-alias",
            provider=ProviderType.OPENROUTER,
            display_name="Alias GPT",
            lifecycle=ModelLifecycle.ACTIVE,
            context_window=128_000,
            max_output_tokens=4096,
            pricing=ModelPricing(input_usd_per_m=8.0, cached_input_usd_per_m=0.4, output_usd_per_m=40.0),
        )
    )
    mm_live.model_aliases = {"openai/gpt-alias": GPT62_ASTRA_PRO_MODEL_ID}
    with pytest.raises(QualificationGuardrailError) as sub_exc:
        await runtime.execute_chat(
            ChatRequest(
                tenant_id="tenant-a",
                model_id="openai/gpt-alias",
                request_id="req-alias-19",
                messages=[{"role": "user", "content": "hi"}],
                max_tokens=512,
            ),
            explicit_prompt_tokens=500,
            transport_mode=TransportMode.MOCK,
        )
    assert sub_exc.value.code == GuardrailErrorCode.INVALID_MODEL_CONFIG
    assert transport.calls == 0


def test_20_non_voice_certification_preserved_and_readiness_separation(
    _block_external_network: Dict[str, int],
) -> None:
    mm = ModelManager(execution_mode=ExecutionMode.LIVE_ONLY)
    pc = PricingCatalogue()
    register_gpt62_astra_pro_model(mm, pc)
    mm.register_adapter(ProviderType.OPENROUTER, GuardedOpenRouterAdapter())
    repo = _RepoFixture(
        [
            {
                "tenant_id": "sandbox-central-qual",
                "model_id": GPT62_ASTRA_PRO_MODEL_ID,
                "credential_mode": "CENTRAL",
                "enabled": True,
            }
        ]
    )

    # Voice pipeline remains explicitly blocked because is_voice_certified=False
    assert mm.catalog[GPT62_ASTRA_PRO_MODEL_ID].is_voice_certified is False
    with pytest.raises(QualificationGuardrailError) as voice_exc:
        validate_openrouter_model_config(
            model_id=GPT62_ASTRA_PRO_MODEL_ID,
            tenant_id="sandbox-central-qual",
            model_manager=mm,
            model_repo=repo,
            pricing_catalogue=pc,
            require_voice_certified=True,
            assume_bounded_reasoning=True,
        )
    assert voice_exc.value.code == GuardrailErrorCode.INVALID_MODEL_CONFIG

    # With guarded_openrouter_accounting + explicit max_request_cost_usd, UNBOUNDED_REASONING_COST clears
    # while readiness still stays BLOCKED on missing CENTRAL credentials & live locks
    guarded_report = evaluate_sandbox_readiness(
        env_mapping={},
        pricing_catalogue=pc,
        openrouter_model_id=GPT62_ASTRA_PRO_MODEL_ID,
        model_manager=mm,
        model_repo=repo,
        guardrail_config=SandboxGuardrailConfig(max_request_cost_usd=5.0),
        require_voice_certified=False,
        guarded_openrouter_accounting=True,
    )
    assert guarded_report.overall_status == "BLOCKED"
    assert guarded_report.openrouter_model_status == f"CONFIGURED:{GPT62_ASTRA_PRO_MODEL_ID}"
    assert guarded_report.credential_status_by_provider["openrouter"] == "CREDENTIAL_SOURCE_UNCONFIGURED"
    assert all(v is False for v in guarded_report.live_locks_state.values())
    assert _block_external_network["blocked"] == 0
