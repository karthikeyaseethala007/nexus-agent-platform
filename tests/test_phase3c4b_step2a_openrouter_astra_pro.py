"""
Phase 3C.4B Step 2A Remediation Tests: OpenRouter `openai/gpt-6.2-astra-pro`.

Strictly offline (zero external DNS, HTTP, WebSocket, or live paid calls).
Verifies additive catalogue registration, capability representation, Pro reasoning
and `reasoning_details` multi-turn continuity, tool-call preservation, streaming SSE
normalization, reasoning-token billing reconciliation, conservative max-request caps,
fail-closed behavior on unbounded reasoning / missing CENTRAL creds / non-voice status,
and disabled live-execution triple locks.
"""

from __future__ import annotations

import json
import socket
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List

import httpx
import pytest
import websockets

from src.core.model_adapters import OpenRouterAdapter
from src.core.model_manager import (
    ChatRequest,
    ExecutionMode,
    ModelManager,
    ProviderNotConfiguredError,
    ProviderType,
    ToolCall,
    ToolDefinition,
    VoiceTierPolicyViolationError,
)
from src.core.pricing_catalogue import PricingCatalogue
from src.voice_engine.contracts import TransportMode
from src.voice_engine.qualification_guardrails import (
    DEFAULT_SANDBOX_MAX_SPEND_USD,
    GPT62_ASTRA_PRO_MODEL_ID,
    GuardrailErrorCode,
    QualificationGuardrailError,
    ReservationOutcome,
    SandboxGuardrailConfig,
    SandboxGuardrailController,
    assert_live_execution_authorized,
    audit_openrouter_contract_for_model,
    build_verified_sandbox_pricing,
    compute_gpt62_astra_pro_bounded_ceiling_usd,
    compute_openrouter_actual_cost_with_reasoning,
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
            raise AssertionError(f"External transport forbidden: {op}")

        return _fn

    monkeypatch.setattr(socket, "getaddrinfo", _guard_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", _guard_connect)
    monkeypatch.setattr(socket, "create_connection", _deny("socket.create_connection"))
    monkeypatch.setattr(websockets, "connect", _deny("websockets.connect"))
    monkeypatch.setattr(httpx.Client, "send", _deny("httpx.Client.send"))
    monkeypatch.setattr(httpx.AsyncClient, "send", _deny("httpx.AsyncClient.send"))
    return attempts


class _RepoFixture:
    def __init__(self, rows: List[Dict[str, Any]]) -> None:
        self._rows = rows

    def list_model_configs(self, tenant_id: str) -> List[Dict[str, Any]]:
        return [r for r in self._rows if r.get("tenant_id") == tenant_id]


def test_01_exact_model_registration_and_non_voice_distinction() -> None:
    mm = ModelManager(execution_mode=ExecutionMode.LIVE_ONLY)
    pc = PricingCatalogue()
    meta = register_gpt62_astra_pro_model(mm, pc)

    assert meta.model_id == "openai/gpt-6.2-astra-pro"
    assert GPT62_ASTRA_PRO_MODEL_ID in mm.catalog
    assert "openai/gpt-4o-mini" in mm.catalog  # Existing entries preserved untouched
    assert meta.context_window == 1_050_000
    assert meta.max_output_tokens == 128_000
    assert meta.supports_reasoning_effort is True
    assert meta.supports_streaming is True
    assert meta.supports_tools is True
    assert meta.supports_structured_output is True
    assert meta.is_voice_certified is False  # Never mislabeled voice-certified

    # Voice pipeline governance rejects non-voice-certified model fail-closed
    with pytest.raises(VoiceTierPolicyViolationError):
        mm.validate_request_governance(
            ChatRequest(
                messages=[{"role": "user", "content": "hi"}],
                model_id=GPT62_ASTRA_PRO_MODEL_ID,
                tenant_id="sandbox-central-qual",
                credential_mode="CENTRAL",
                is_voice=True,
            ),
            meta,
        )


def test_02_reasoning_request_reasoning_details_continuity_and_tool_calls() -> None:
    mm = ModelManager(execution_mode=ExecutionMode.LIVE_ONLY)
    meta = register_gpt62_astra_pro_model(mm)
    adapter = mm.adapters[ProviderType.OPENROUTER]
    assert isinstance(adapter, OpenRouterAdapter)

    req = ChatRequest(
        messages=[
            {"role": "user", "content": "Inspect system ledger."},
            {
                "role": "assistant",
                "content": "",
                "reasoning_details": [{"type": "reasoning.encrypted", "data": "enc_step_1_blob"}],
                "tool_calls": [
                    {
                        "id": "call_astra_001",
                        "type": "function",
                        "function": {"name": "read_ledger", "arguments": '{"limit": 5}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_astra_001", "content": '{"rows": []}'},
        ],
        model_id=GPT62_ASTRA_PRO_MODEL_ID,
        tenant_id="sandbox-central-qual",
        credential_mode="CENTRAL",
        reasoning_effort="high",
        max_tokens=4096,
        tools=[ToolDefinition(name="read_ledger", description="Read", parameters={"type": "object"})],
    )
    payload = adapter.normalize_request(req, meta, stream=True)
    assert payload["model"] == "openai/gpt-6.2-astra-pro"
    assert payload["reasoning"] == {"effort": "high"}
    assert payload["max_tokens"] == 4096
    assert payload["messages"][1]["reasoning_details"] == [{"type": "reasoning.encrypted", "data": "enc_step_1_blob"}]
    assert payload["messages"][1]["tool_calls"][0]["id"] == "call_astra_001"
    assert payload["messages"][2]["tool_call_id"] == "call_astra_001"

    raw_response = {
        "id": "gen-astra-123",
        "choices": [
            {
                "message": {
                    "content": "Ledger is clean.",
                    "reasoning_details": [{"type": "reasoning.text", "text": "INTERNAL_COT_DO_NOT_SHOW"}],
                    "tool_calls": [
                        {
                            "id": "call_astra_002",
                            "type": "function",
                            "function": {"name": "read_ledger", "arguments": '{"limit": 10}'},
                        }
                    ],
                }
            }
        ],
        "usage": {
            "prompt_tokens": 1200,
            "completion_tokens": 3500,
            "total_tokens": 4700,
            "completion_tokens_details": {"reasoning_tokens": 3100},
        },
    }
    norm = adapter.normalize_response(raw_response, meta)
    assert norm.content == "Ledger is clean."
    assert "INTERNAL_COT_DO_NOT_SHOW" not in norm.content
    assert norm.reasoning_details == [{"type": "reasoning.text", "text": "INTERNAL_COT_DO_NOT_SHOW"}]
    assert norm.tool_calls == [ToolCall(id="call_astra_002", name="read_ledger", arguments={"limit": 10})]


@pytest.mark.asyncio
async def test_03_streaming_sse_normalization_with_injected_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sse_lines = [
        'data: {"id": "gen-s1", "choices": [{"delta": {"reasoning_details": [{"type": "reasoning.text", "text": "hidden_thought"}], "tool_calls": [{"index": 0, "id": "call_stream_77", "function": {"name": "lookup", "arguments": ""}}]}}]}',
        'data: {"id": "gen-s1", "choices": [{"delta": {"content": "Verified output.", "tool_calls": [{"index": 0, "function": {"arguments": "{\\"q\\":\\"x\\"}"}}]}}]}',
        'data: {"id": "gen-s1", "choices": [], "usage": {"prompt_tokens": 500, "completion_tokens": 900, "total_tokens": 1400, "completion_tokens_details": {"reasoning_tokens": 800}}}',
        "data: [DONE]",
    ]

    class _FakeStreamResp:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            for ln in sse_lines:
                yield ln

    class _FakeAsyncClient:
        def stream(self, method: str, url: str, **kwargs: Any):
            return _FakeStreamResp()

        async def aclose(self) -> None:
            pass

    mm = ModelManager(execution_mode=ExecutionMode.LIVE_ONLY)
    meta = register_gpt62_astra_pro_model(mm)
    adapter = OpenRouterAdapter(http_client=_FakeAsyncClient())
    req = ChatRequest(
        messages=[{"role": "user", "content": "test"}],
        model_id=GPT62_ASTRA_PRO_MODEL_ID,
        tenant_id="sandbox-central-qual",
        credential_mode="CENTRAL",
        reasoning_effort="medium",
    )

    chunks = []
    async for ch in adapter.execute_stream(req, meta, "sbx-key-not-live"):
        chunks.append(ch)

    assert len(chunks) == 3
    assert chunks[0].reasoning_details == [{"type": "reasoning.text", "text": "hidden_thought"}]
    assert chunks[0].tool_calls[0].id == "call_stream_77"
    assert chunks[0].tool_calls[0].name == "lookup"
    assert "hidden_thought" not in "".join(c.delta_text for c in chunks)
    assert chunks[1].delta_text == "Verified output."
    assert chunks[2].usage is not None and chunks[2].usage.completion_tokens == 900


def test_04_model_specific_pricing_reasoning_cost_and_unbounded_fail_closed() -> None:
    mm = ModelManager(execution_mode=ExecutionMode.LIVE_ONLY)
    pc = PricingCatalogue()
    register_gpt62_astra_pro_model(mm, pc)

    rec = pc.get_pricing("openrouter", GPT62_ASTRA_PRO_MODEL_ID, context_length_tier="<=272k")
    assert rec is not None
    assert rec.standard_input_usd_per_m == 8.00
    assert rec.standard_output_usd_per_m == 40.00
    assert rec.cached_input_usd_per_m == 0.40
    assert rec.cache_write_usd_per_m == 10.00

    # 1) Reasoning tokens billed at $40/1M even when excluded from completion_tokens
    # 10,000 uncached input ($0.08) + 2,000 visible + 8,000 separate reasoning ($0.40) = $0.48
    cost_sep = compute_openrouter_actual_cost_with_reasoning(
        prompt_tokens=10_000,
        completion_tokens=2_000,
        reasoning_tokens=8_000,
        total_tokens=20_000,
    )
    assert cost_sep == pytest.approx(0.48, abs=1e-6)

    # 2) Cache write & cached read accurate accounting
    # 5,000 uncached in ($0.04) + 5,000 cache read ($0.002) + 5,000 cache write ($0.05) + 10,000 out/reasoning ($0.40) = $0.492
    cost_cache = compute_openrouter_actual_cost_with_reasoning(
        prompt_tokens=15_000,
        cached_tokens=5_000,
        cache_write_tokens=5_000,
        completion_tokens=10_000,
        reasoning_tokens=9_000,
        total_tokens=25_000,
    )
    assert cost_cache == pytest.approx(0.492, abs=1e-6)

    # 3) >272k input fails closed (higher unverified long-context tier)
    with pytest.raises(QualificationGuardrailError) as over_ctx:
        compute_gpt62_astra_pro_bounded_ceiling_usd(
            pricing_catalogue=pc,
            max_prompt_tokens=300_000,
            max_output_tokens=4096,
        )
    assert over_ctx.value.code == GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE

    # 4) Unknown/empty usage fails closed (never settles as $0.00)
    with pytest.raises(QualificationGuardrailError) as zero_usage:
        compute_openrouter_actual_cost_with_reasoning(
            prompt_tokens=0,
            completion_tokens=0,
            reasoning_tokens=None,
            total_tokens=0,
        )
    assert zero_usage.value.code == GuardrailErrorCode.UNBOUNDED_REASONING_COST

    # 5) Default readiness blocks unmodified Phase 3B OpenRouterAdapter contract for Pro model
    audit = audit_openrouter_contract_for_model(mm, GPT62_ASTRA_PRO_MODEL_ID)
    assert audit["catalogued"] is True
    assert audit["is_voice_certified"] is False
    assert len(audit["protected_contract_gaps"]) >= 3

    bundle = build_verified_sandbox_pricing(
        pricing_catalogue=pc,
        openrouter_model_id=GPT62_ASTRA_PRO_MODEL_ID,
        openrouter_model_meta=mm.catalog[GPT62_ASTRA_PRO_MODEL_ID],
    )
    assert "openrouter" in bundle.blocked_providers
    assert GPT62_ASTRA_PRO_MODEL_ID in bundle.blocked_providers["openrouter"]


def test_05_bounded_ceiling_usd50_cap_and_concurrent_reservation() -> None:
    mm = ModelManager(execution_mode=ExecutionMode.LIVE_ONLY)
    pc = PricingCatalogue()
    register_gpt62_astra_pro_model(mm, pc)

    # Bounded <=272k request: e.g. 16,000 input ($0.128) + 8,192 max output/reasoning ($0.32768) = $0.455681
    ceil = compute_gpt62_astra_pro_bounded_ceiling_usd(
        pricing_catalogue=pc,
        max_prompt_tokens=16_000,
        max_output_tokens=8_192,
    )
    assert ceil == pytest.approx(0.455681, abs=1e-5)

    # Enforce aggregate USD 50 budget atomically under concurrent requests
    ctrl = SandboxGuardrailController(
        config=SandboxGuardrailConfig(max_spend_usd=DEFAULT_SANDBOX_MAX_SPEND_USD, max_requests=100, max_prompts=50),
        pricing_usd_per_request={"openrouter": 12.0},
    )

    def _try(_i: int) -> bool:
        try:
            ctrl.reserve_request(provider="openrouter", transport_mode=TransportMode.INJECTED)
            return True
        except QualificationGuardrailError as exc:
            assert exc.code == GuardrailErrorCode.BUDGET_CAP_EXCEEDED
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(_try, range(10)))
    assert sum(outcomes) == 4  # 4 * $12 = $48 <= $50

    # Ambiguous settlement retains conservative hold
    ctrl2 = SandboxGuardrailController(
        config=SandboxGuardrailConfig(max_spend_usd=50.0),
        pricing_usd_per_request={"openrouter": 30.0},
    )
    r1 = ctrl2.reserve_request(provider="openrouter", transport_mode=TransportMode.INJECTED)
    ctrl2.settle_reservation(r1.reservation_id, outcome=ReservationOutcome.AMBIGUOUS)
    assert ctrl2.snapshot()["retained_ambiguous_usd"] == pytest.approx(30.0)
    with pytest.raises(QualificationGuardrailError):
        ctrl2.reserve_request(provider="openrouter", transport_mode=TransportMode.INJECTED)


def test_06_central_creds_live_only_and_triple_locks_required(
    _block_external_network: Dict[str, int],
) -> None:
    mm = ModelManager(execution_mode=ExecutionMode.LIVE_ONLY)
    pc = PricingCatalogue()
    register_gpt62_astra_pro_model(mm, pc)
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

    # LIVE_ONLY blocks mock fallback; require_voice_certified=True rejects Pro model
    with pytest.raises(QualificationGuardrailError) as voice_blk:
        validate_openrouter_model_config(
            model_id=GPT62_ASTRA_PRO_MODEL_ID,
            tenant_id="sandbox-central-qual",
            model_manager=mm,
            model_repo=repo,
            pricing_catalogue=pc,
            require_voice_certified=True,
            require_live_only=True,
            assume_bounded_reasoning=True,
        )
    assert voice_blk.value.code == GuardrailErrorCode.INVALID_MODEL_CONFIG

    # Text reasoning validation succeeds only with explicit bounded assumption,
    # while readiness still blocks on missing CENTRAL credentials & unbounded Pro contract & triple lock
    with pytest.raises(ProviderNotConfiguredError):
        mm.register_adapter(ProviderType.MOCK, object())  # type: ignore[arg-type]

    report = evaluate_sandbox_readiness(
        env_mapping={},
        pricing_catalogue=pc,
        openrouter_model_id=GPT62_ASTRA_PRO_MODEL_ID,
        model_manager=mm,
        model_repo=repo,
        require_voice_certified=False,
    )
    assert report.overall_status == "BLOCKED"
    assert report.credential_status_by_provider["openrouter"] == "CREDENTIAL_SOURCE_UNCONFIGURED"
    assert report.pricing_status_by_provider["openrouter"] == "UNKNOWN_PROVIDER_PRICE"
    assert report.openrouter_model_status == "UNBOUNDED_REASONING_COST"
    assert all(v is False for v in report.live_locks_state.values())

    with pytest.raises(QualificationGuardrailError) as lock_exc:
        assert_live_execution_authorized(SandboxGuardrailConfig(allow_live_execution=False), env_mapping={})
    assert lock_exc.value.code == GuardrailErrorCode.LIVE_EXECUTION_DISABLED
    assert _block_external_network["blocked"] == 0
