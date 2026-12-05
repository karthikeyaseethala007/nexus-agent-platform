"""
Phase 3B.2 P0.3 Tests — OpenRouter Gateway (`DEC-008`), Explicit `CENTRAL` vs `TENANT`
Credential Modes (`DEC-009`), Opaque `reasoning_details`, Tool-Call Safety,
Streaming SSE, Fail-Closed No-Mock Fallback, and Attribution Ledger.

Zero live OpenRouter API requests: all HTTP/SSE calls run against httpx.MockTransport / respx.
"""

from __future__ import annotations

import json
import secrets
from typing import Any, Dict, List

import httpx
import pytest
import respx
from pydantic import BaseModel

from src.core.model_adapters import OpenAIAdapter, OpenRouterAdapter, ProviderAuthenticationError
from src.core.model_manager import (
    ChatRequest,
    CredentialMode,
    CredentialModeError,
    ExecutionMode,
    GatewayFallbackPolicyError,
    MockProviderAdapter,
    ModelLifecycle,
    ModelManager,
    ModelMetadata,
    ModelPricing,
    ProviderNotConfiguredError,
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderType,
    TokenUsage,
    ToolDefinition,
)
from src.core.observability import TelemetrySpan
from src.core.pricing_catalogue import PricingCatalogue, ProcessingMode, VerificationStatus, VersionedPricingRecord
from src.core.schema_migrations import apply_schema_migrations
from src.core.model_persistence import PostgresModelRepository

pytestmark = pytest.mark.unit


class BillingQuoteSchema(BaseModel):
    quote_id: str
    total_usd: float


def _openrouter_meta(
    model_id: str = "openai/gpt-5.2",
    reasoning: bool = True,
    tools: bool = True,
    structured: bool = True,
) -> ModelMetadata:
    return ModelMetadata(
        model_id=model_id,
        provider=ProviderType.OPENROUTER,
        display_name=model_id,
        lifecycle=ModelLifecycle.ACTIVE,
        context_window=128000,
        max_output_tokens=8192,
        pricing=ModelPricing(input_usd_per_m=2.0, cached_input_usd_per_m=0.2, output_usd_per_m=8.0),
        supports_streaming=True,
        supports_tools=tools,
        supports_structured_output=structured,
        supports_reasoning_effort=reasoning,
        is_voice_certified=True,
    )


@pytest.mark.asyncio
async def test_openrouter_central_vs_tenant_credential_isolation_and_no_silent_switch():
    seen_auth_headers: List[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth_headers.append(request.headers.get("authorization", ""))
        return httpx.Response(
            200,
            headers={"x-request-id": "or-req-central-01"},
            json={
                "id": "gen-openrouter-01",
                "choices": [{"message": {"role": "assistant", "content": "Approved via OpenRouter"}}],
                "usage": {
                    "prompt_tokens": 1000,
                    "prompt_tokens_details": {"cached_tokens": 200},
                    "completion_tokens": 100,
                    "total_tokens": 1100,
                },
            },
        )

    adapter = OpenRouterAdapter(http_transport=httpx.MockTransport(handler))
    mm = ModelManager(
        execution_mode=ExecutionMode.LIVE_ONLY,
        central_openrouter_key_resolver=lambda: "sk-or-central-nexus-key-0001",
    )
    mm.register_model(_openrouter_meta("openai/gpt-5.2"))
    mm.register_adapter(ProviderType.OPENROUTER, adapter)
    mm.set_tenant_credential("tenant-b", "openrouter", "sk-or-tenant-b-secret-key-9999")
    mm.set_tenant_quota_usd("tenant-a", 1.00)

    # 1. Explicit CENTRAL mode uses central key and records attribution
    req_central = ChatRequest(
        messages=[{"role": "user", "content": "Hello"}],
        model_id="openai/gpt-5.2",
        tenant_id="tenant-a",
        agent_id="agent-support-1",
        credential_mode=CredentialMode.CENTRAL.value,
        request_id="req-trace-central-1",
    )
    resp_c = await mm.execute_chat_with_fallback(req_central)
    assert resp_c.credential_mode == "CENTRAL"
    assert seen_auth_headers[-1] == "Bearer sk-or-central-nexus-key-0001"
    # Cost: (800/1M * 2.0) + (200/1M * 0.2) + (100/1M * 8.0) = 0.0016 + 0.00004 + 0.0008 = 0.00244
    assert resp_c.cost_usd == pytest.approx(0.00244, abs=1e-6)
    assert mm.usage_records[-1].agent_id == "agent-support-1"
    assert mm.usage_records[-1].credential_mode == "CENTRAL"
    assert mm.usage_records[-1].request_id == "req-trace-central-1"

    # 2. Explicit TENANT mode uses Tenant B's own key
    req_tenant_b = ChatRequest(
        messages=[{"role": "user", "content": "Hello"}],
        model_id="openai/gpt-5.2",
        tenant_id="tenant-b",
        agent_id="agent-sales-2",
        credential_mode=CredentialMode.TENANT.value,
        request_id="req-trace-tenant-b-1",
    )
    resp_b = await mm.execute_chat_with_fallback(req_tenant_b)
    assert resp_b.credential_mode == "TENANT"
    assert seen_auth_headers[-1] == "Bearer sk-or-tenant-b-secret-key-9999"

    # 3. TENANT mode with missing key MUST FAIL CLOSED (NEVER fall back to CENTRAL key!)
    req_tenant_a_missing = ChatRequest(
        messages=[{"role": "user", "content": "Hello"}],
        model_id="openai/gpt-5.2",
        tenant_id="tenant-a",
        credential_mode=CredentialMode.TENANT.value,
    )
    with pytest.raises(CredentialModeError, match="no central key fallback permitted"):
        await mm.execute_chat_with_fallback(req_tenant_a_missing)

    # 4. Missing credential_mode fails closed
    with pytest.raises(CredentialModeError):
        await mm.execute_chat_with_fallback(
            ChatRequest(messages=[{"role": "user", "content": "Hello"}], model_id="openai/gpt-5.2", tenant_id="tenant-a")
        )

    # 5. CENTRAL quota ceiling blocks overspend
    mm.set_tenant_quota_usd("tenant-a", 0.001)
    with pytest.raises(CredentialModeError, match="quota"):
        await mm.execute_chat_with_fallback(req_central)


@pytest.mark.asyncio
async def test_no_silent_mock_or_direct_provider_fallback():
    # Default construction in LIVE_ONLY registers OpenRouterAdapter and resolves default tiers to OpenRouter
    mm_default = ModelManager(execution_mode=ExecutionMode.LIVE_ONLY)
    assert ProviderType.OPENROUTER in mm_default.adapters
    assert ProviderType.MOCK not in mm_default.adapters
    default_model_id = mm_default.resolve_model_id(ChatRequest(messages=[{"role": "user", "content": "hi"}]))
    assert mm_default.catalog[default_model_id].provider == ProviderType.OPENROUTER

    # When OpenRouter adapter explicitly omitted, LIVE_ONLY fails closed (never falls back to mock)
    mm = ModelManager(execution_mode=ExecutionMode.LIVE_ONLY, register_default_openrouter=False)
    mm.register_model(_openrouter_meta("openai/gpt-5.2"))

    with pytest.raises(ProviderNotConfiguredError):
        mm.register_adapter(ProviderType.MOCK, MockProviderAdapter())

    with pytest.raises(ProviderNotConfiguredError, match="Silent mock fallback is strictly prohibited"):
        await mm.execute_chat_with_fallback(
            ChatRequest(
                messages=[{"role": "user", "content": "test"}],
                model_id="openai/gpt-5.2",
                tenant_id="t1",
                credential_mode="CENTRAL",
            )
        )

    # Rejects direct-provider fallback when primary is OpenRouter (DEC-008)
    adapter = OpenRouterAdapter(http_transport=httpx.MockTransport(lambda r: httpx.Response(503, json={"error": {"message": "down"}})))
    mm.register_adapter(ProviderType.OPENROUTER, adapter)
    mm_req = ChatRequest(messages=[{"role": "user", "content": "test"}], model_id="openai/gpt-5.2", tenant_id="t1", credential_mode="CENTRAL")
    with pytest.raises(GatewayFallbackPolicyError):
        await mm.execute_chat_with_fallback(mm_req, fallback_candidates=["claude-sonnet-5"])


@pytest.mark.asyncio
async def test_openrouter_reasoning_details_preserved_and_scrubbed_and_sse_streaming():
    captured_payloads: List[Dict[str, Any]] = []
    turn_counter = {"n": 0}
    opaque_reasoning = [{"type": "reasoning.encrypted", "id": "rs_01", "data": "opaque_secret_chain_payload"}]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "anthropic/claude-sonnet-4.5",
                            "name": "Claude Sonnet 4.5",
                            "context_length": 200000,
                            "supported_parameters": ["tools", "reasoning", "structured_outputs"],
                            "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
                            "top_provider": {"max_completion_tokens": 16384},
                            "pricing": {"prompt": "0.000003", "completion": "0.000015", "input_cache_read": "0.0000003"},
                        }
                    ]
                },
            )

        body = json.loads(request.content.decode())
        captured_payloads.append(body)
        if body.get("stream"):
            sse_bytes = (
                'data: {"id":"stream-1","choices":[{"delta":{"content":"Hello "}}]}\n\n'
                'data: {"id":"stream-1","choices":[{"delta":{"content":"world","reasoning_details":[{"type":"reasoning.text","text":"hidden"}]},"finish_reason":"stop"}]}\n\n'
                'data: {"id":"stream-1","choices":[],"usage":{"prompt_tokens":50,"completion_tokens":10,"total_tokens":60}}\n\n'
                "data: [DONE]\n\n"
            ).encode()
            return httpx.Response(200, content=sse_bytes, headers={"content-type": "text/event-stream"})

        turn_counter["n"] += 1
        return httpx.Response(
            200,
            json={
                "id": f"or-turn-{turn_counter['n']}",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Final answer",
                            "reasoning_details": opaque_reasoning,
                            "tool_calls": [
                                {"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": "{\"q\":\"status\"}"}}
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
            },
        )

    adapter = OpenRouterAdapter(http_transport=httpx.MockTransport(handler))
    catalogue_models = await adapter.fetch_models_catalogue(credential="sk-or-cat")
    assert len(catalogue_models) == 1
    assert catalogue_models[0].model_id == "anthropic/claude-sonnet-4.5"
    assert catalogue_models[0].supports_reasoning_effort is True

    mm = ModelManager(
        execution_mode=ExecutionMode.LIVE_ONLY,
        central_openrouter_key_resolver=lambda: "sk-or-central-01",
    )
    mm.register_model(catalogue_models[0])
    mm.register_adapter(ProviderType.OPENROUTER, adapter)

    # Turn 1: reasoning_details returned opaquely, NOT appended to visible response.content
    r1 = await mm.execute_chat_with_fallback(
        ChatRequest(
            messages=[{"role": "user", "content": "Check status"}],
            model_id="anthropic/claude-sonnet-4.5",
            tenant_id="t-reason",
            credential_mode="CENTRAL",
            reasoning_effort="high",
            tools=[ToolDefinition(name="lookup", description="Lookup", parameters={"type": "object"})],
        )
    )
    assert r1.content == "Final answer"
    assert "opaque_secret_chain_payload" not in r1.content
    assert r1.reasoning_details == opaque_reasoning

    # Turn 2: reasoning_details preserved verbatim on continuation assistant message
    await mm.execute_chat_with_fallback(
        ChatRequest(
            messages=[
                {"role": "user", "content": "Check status"},
                {
                    "role": "assistant",
                    "content": "Final answer",
                    "reasoning_details": r1.reasoning_details,
                    "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": "{\"q\":\"status\"}"}}],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "{\"ok\":true}"},
            ],
            model_id="anthropic/claude-sonnet-4.5",
            tenant_id="t-reason",
            credential_mode="CENTRAL",
        )
    )
    assert captured_payloads[1]["messages"][1]["reasoning_details"] == opaque_reasoning

    # SSE stream preserves chunks without leaking errors
    chunks = []
    async for ch in mm.execute_stream(
        ChatRequest(messages=[{"role": "user", "content": "Hi"}], model_id="anthropic/claude-sonnet-4.5", tenant_id="t-reason", credential_mode="CENTRAL")
    ):
        chunks.append(ch)
    assert "".join(c.delta_text for c in chunks) == "Hello world"
    assert chunks[-1].usage.total_tokens == 60

    # Telemetry span redacts reasoning_details
    span = TelemetrySpan("model.call")
    span.set_attribute("reasoning_details", r1.reasoning_details)
    assert "opaque_secret_chain_payload" not in str(span.to_dict())


@pytest.mark.asyncio
async def test_malformed_tool_json_raises_and_usage_error_never_swallowed():
    def bad_tool_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "or-bad-tool",
                "choices": [{"message": {"role": "assistant", "content": "", "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "wire", "arguments": "{broken"}}]}}]
            },
        )

    or_adapter = OpenRouterAdapter(http_transport=httpx.MockTransport(bad_tool_handler))
    meta = _openrouter_meta()
    with pytest.raises(ProviderResponseError, match="Malformed OpenRouter tool arguments JSON"):
        await or_adapter.execute_chat(ChatRequest(messages=[{"role": "user", "content": "x"}], model_id=meta.model_id), meta, "k")

    # OpenAIAdapter also raises ProviderResponseError instead of silent {}
    oa = OpenAIAdapter()
    with pytest.raises(ProviderResponseError, match="Malformed OpenAI tool call arguments JSON"):
        oa.normalize_response({"choices": [{"message": {"tool_calls": [{"id": "1", "function": {"name": "x", "arguments": "{bad"}}]}}]}, meta)

    # Calculate cost does NOT swallow missing pricing error
    cat = PricingCatalogue()
    mm = ModelManager(pricing_catalogue=cat, execution_mode=ExecutionMode.MOCK_ALLOWED)
    with pytest.raises(ValueError, match="No pricing metadata"):
        mm.calculate_cost(_openrouter_meta("openrouter/unlisted-model"), TokenUsage(100, 0, 50, 150))
