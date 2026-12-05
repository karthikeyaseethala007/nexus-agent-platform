"""
Nexus Model Manager: Local Test Suite (Phase 3A.2.2)
Covers all 16 core Model Manager validation scenarios with mocked providers.
Distinguishes simulated results from real provider benchmarks.
"""

import pytest
import asyncio
from pydantic import BaseModel, Field

pytestmark = pytest.mark.unit

from src.core.model_manager import (
    ModelManager,
    ModelMetadata,
    ModelPricing,
    ModelLifecycle,
    ModelTier,
    ProviderType,
    ChatRequest,
    ChatResponse,
    ToolDefinition,
    ToolCall,
    TokenUsage,
    StreamChunk,
    MockProviderAdapter,
    ModelManagerError,
    CapabilityNotSupportedError,
    StructuredOutputValidationError,
    VoiceTierPolicyViolationError,
    TenantProviderPolicyViolationError,
    TenantCredentialIsolationError,
    DuplicateToolExecutionError,
    AmbiguousToolExecutionError,
    InvalidStateTransitionError,
    ProviderTimeoutError,
    ProviderRateLimitError,
    ProviderResponseError,
    AllProvidersUnavailableError,
)


class UserProfileSchema(BaseModel):
    user_id: str
    name: str
    account_balance: float


class InvalidSchema(BaseModel):
    mandatory_field_missing: int


@pytest.fixture
def model_manager():
    mm = ModelManager()
    # Register mock adapter for all providers to enable pure local testing
    mock_adapter = MockProviderAdapter()
    for prov in ProviderType:
        mm.register_adapter(prov, mock_adapter)
        mm.set_tenant_credential("default_tenant", prov.value, "mock_test_key")
        mm.set_tenant_credential("tenant_restricted", prov.value, "mock_test_key")
    return mm


# ---------------------------------------------------------------------------
# Test 1: Provider Adapter Normalization
# ---------------------------------------------------------------------------
def test_provider_adapter_normalization(model_manager):
    adapter = model_manager.adapters[ProviderType.MOCK]
    meta = model_manager.catalog["gpt-6.1-sol"]
    req = ChatRequest(
        messages=[{"role": "user", "content": "Hello"}],
        model_id="gpt-6.1-sol",
        temperature=0.5,
        max_tokens=500,
        tools=[ToolDefinition(name="fetch_data", description="Fetches info", parameters={})],
    )
    normalized = adapter.normalize_request(req, meta)
    assert normalized["model"] == "gpt-6.1-sol"
    assert normalized["temperature"] == 0.5
    assert len(normalized["tools"]) == 1
    assert normalized["tools"][0]["name"] == "fetch_data"

    raw_response = {
        "content": "Normalized test output",
        "prompt_tokens": 80,
        "cached_tokens": 10,
        "completion_tokens": 25,
        "total_tokens": 105,
    }
    chat_resp = adapter.normalize_response(raw_response, meta)
    assert chat_resp.content == "Normalized test output"
    assert chat_resp.usage.prompt_tokens == 80
    assert chat_resp.usage.cached_tokens == 10
    assert chat_resp.usage.completion_tokens == 25


# ---------------------------------------------------------------------------
# Test 2: Streaming Normalization
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_streaming_normalization(model_manager):
    adapter = MockProviderAdapter()
    adapter.custom_reply_text = "Nexus agent streaming test chunk"
    meta = model_manager.catalog["gpt-6-luna"]
    req = ChatRequest(messages=[{"role": "user", "content": "Stream me"}], model_id="gpt-6-luna")

    chunks = []
    async for chunk in adapter.execute_stream(req, meta, "dummy_cred"):
        chunks.append(chunk)

    assert len(chunks) > 1
    full_text = "".join(c.delta_text for c in chunks)
    assert full_text == "Nexus agent streaming test chunk"
    final_chunk = chunks[-1]
    assert final_chunk.finish_reason == "stop"
    assert final_chunk.usage is not None


# ---------------------------------------------------------------------------
# Test 3: Tool-Call Normalization
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_tool_call_normalization(model_manager):
    adapter = MockProviderAdapter()
    expected_tc = ToolCall(id="call_998", name="query_weather", arguments={"city": "Tokyo"})
    adapter.custom_tool_calls = [expected_tc]
    model_manager.register_adapter(ProviderType.OPENAI, adapter)

    req = ChatRequest(
        messages=[{"role": "user", "content": "What is the weather?"}],
        model_id="gpt-6.1-sol",
        tools=[ToolDefinition(name="query_weather", description="Weather query", parameters={"city": "string"})],
    )
    resp = await model_manager.execute_chat_with_fallback(req)
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].id == "call_998"
    assert resp.tool_calls[0].name == "query_weather"
    assert resp.tool_calls[0].arguments == {"city": "Tokyo"}


# ---------------------------------------------------------------------------
# Test 4: Structured-Output Validation
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_structured_output_validation_success(model_manager):
    adapter = MockProviderAdapter()
    adapter.custom_reply_text = '{"user_id": "usr_42", "name": "Alice", "account_balance": 1500.50}'
    model_manager.register_adapter(ProviderType.OPENAI, adapter)

    req = ChatRequest(
        messages=[{"role": "user", "content": "Get user"}],
        model_id="gpt-6.1-sol",
        response_schema=UserProfileSchema,
    )
    resp = await model_manager.execute_chat_with_fallback(req)
    assert resp.structured_data is not None
    assert isinstance(resp.structured_data, UserProfileSchema)
    assert resp.structured_data.user_id == "usr_42"
    assert resp.structured_data.account_balance == 1500.50


@pytest.mark.asyncio
async def test_structured_output_validation_failure(model_manager):
    adapter = MockProviderAdapter()
    adapter.custom_reply_text = '{"user_id": "usr_42"}'  # Missing required fields
    model_manager.register_adapter(ProviderType.OPENAI, adapter)

    req = ChatRequest(
        messages=[{"role": "user", "content": "Get user"}],
        model_id="gpt-6.1-sol",
        response_schema=UserProfileSchema,
    )
    with pytest.raises(StructuredOutputValidationError) as exc:
        await model_manager.execute_chat_with_fallback(req)
    assert "schema validation" in str(exc.value)


# ---------------------------------------------------------------------------
# Test 5: Timeout Handling
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_timeout_handling(model_manager):
    adapter = MockProviderAdapter()
    adapter.fail_with_timeout = True
    model_manager.register_adapter(ProviderType.OPENAI, adapter)

    req = ChatRequest(messages=[{"role": "user", "content": "Timeout test"}], model_id="gpt-6.1-sol")
    with pytest.raises(AllProvidersUnavailableError) as exc:
        await model_manager.execute_chat_with_fallback(req)
    assert "timeout" in str(exc.value).lower()


# ---------------------------------------------------------------------------
# Test 6: Rate-Limit Handling (HTTP 429)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_rate_limit_handling(model_manager):
    adapter = MockProviderAdapter()
    adapter.fail_with_rate_limit = True
    model_manager.register_adapter(ProviderType.OPENAI, adapter)

    req = ChatRequest(messages=[{"role": "user", "content": "Rate limit test"}], model_id="gpt-6.1-sol")
    with pytest.raises(AllProvidersUnavailableError) as exc:
        await model_manager.execute_chat_with_fallback(req)
    assert "429" in str(exc.value)


# ---------------------------------------------------------------------------
# Test 7: Provider Fallback Cascade
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_provider_fallback_cascade_success(model_manager):
    # Primary fails with 500, fallback succeeds
    failing_adapter = MockProviderAdapter()
    failing_adapter.fail_with_500 = True
    model_manager.register_adapter(ProviderType.OPENAI, failing_adapter)

    working_adapter = MockProviderAdapter()
    working_adapter.custom_reply_text = "Fallback to Anthropic succeeded"
    model_manager.register_adapter(ProviderType.ANTHROPIC, working_adapter)

    req = ChatRequest(messages=[{"role": "user", "content": "Test fallback"}], model_id="gpt-6.1-sol")
    resp = await model_manager.execute_chat_with_fallback(
        req, fallback_candidates=["claude-sonnet-5"]
    )
    assert resp.content == "Fallback to Anthropic succeeded"
    assert resp.model_id == "claude-sonnet-5"
    assert resp.provider == ProviderType.ANTHROPIC.value


# ---------------------------------------------------------------------------
# Test 8: Duplicate Tool-Execution Prevention
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_duplicate_tool_execution_prevention(model_manager):
    adapter = MockProviderAdapter()
    # Model generates tool call with already executed ID
    duplicate_tc = ToolCall(id="call_already_executed_101", name="charge_card", arguments={"amount": 50})
    adapter.custom_tool_calls = [duplicate_tc]
    model_manager.register_adapter(ProviderType.OPENAI, adapter)

    req = ChatRequest(
        messages=[{"role": "user", "content": "Charge user"}],
        model_id="gpt-6.1-sol",
        executed_tool_call_ids={"call_already_executed_101"},
    )
    with pytest.raises(DuplicateToolExecutionError) as exc:
        await model_manager.execute_chat_with_fallback(req)
    assert "Duplicate execution prevented" in str(exc.value)


# ---------------------------------------------------------------------------
# Test 9: Tenant Provider Allowlists
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_tenant_provider_allowlist_enforcement(model_manager):
    model_manager.set_tenant_allowlist("tenant_restricted", {"gpt-6-luna"})

    # Permitted model
    req_ok = ChatRequest(
        messages=[{"role": "user", "content": "Hi"}],
        model_id="gpt-6-luna",
        tenant_id="tenant_restricted",
    )
    resp = await model_manager.execute_chat_with_fallback(req_ok)
    assert resp.model_id == "gpt-6-luna"

    # Restricted model
    req_blocked = ChatRequest(
        messages=[{"role": "user", "content": "Hi"}],
        model_id="claude-opus-5",
        tenant_id="tenant_restricted",
    )
    with pytest.raises(TenantProviderPolicyViolationError) as exc:
        await model_manager.execute_chat_with_fallback(req_blocked)
    assert "not authorized to invoke model" in str(exc.value)


# ---------------------------------------------------------------------------
# Test 10: Tenant Credential Isolation
# ---------------------------------------------------------------------------
def test_tenant_credential_isolation(model_manager):
    model_manager.set_tenant_credential("tenant_alpha", "openai", "sk-alpha-secret")
    model_manager.set_tenant_credential("tenant_beta", "openai", "sk-beta-secret")

    assert model_manager.get_tenant_credential("tenant_alpha", ProviderType.OPENAI) == "sk-alpha-secret"
    assert model_manager.get_tenant_credential("tenant_beta", ProviderType.OPENAI) == "sk-beta-secret"

    with pytest.raises(TenantCredentialIsolationError):
        model_manager.get_tenant_credential("tenant_gamma", ProviderType.ANTHROPIC)


# ---------------------------------------------------------------------------
# Test 11: Pricing and Token Accounting
# ---------------------------------------------------------------------------
def test_pricing_and_token_accounting(model_manager):
    meta = model_manager.catalog["gpt-6.1-sol"]
    # Standard: $2.00 / 1M uncached in, $0.10 / 1M cache, $10.00 / 1M out
    usage = TokenUsage(prompt_tokens=1000, cached_tokens=500, completion_tokens=200, total_tokens=1200)

    cost_standard = model_manager.calculate_cost(meta, usage, is_batch=False)
    # ((1000 - 500)/1M * 2.00) + (500/1M * 0.10) + (200/1M * 10.00) = 0.001 + 0.00005 + 0.002 = 0.00305
    assert cost_standard == pytest.approx(0.00305, abs=1e-5)

    # Batch (50% discount)
    cost_batch = model_manager.calculate_cost(meta, usage, is_batch=True)
    assert cost_batch == pytest.approx(0.001525, abs=1e-5)

    # Regional multiplier (e.g. Anthropic US region 1.1x)
    anthropic_meta = model_manager.catalog["claude-opus-5"]
    anth_usage = TokenUsage(prompt_tokens=1000, cached_tokens=0, completion_tokens=100, total_tokens=1100)
    # (1000/1M * 5.00) + (100/1M * 25.00) = 0.005 + 0.0025 = 0.0075
    cost_anth_standard = model_manager.calculate_cost(anthropic_meta, anth_usage, is_us_region=False)
    cost_anth_us = model_manager.calculate_cost(anthropic_meta, anth_usage, is_us_region=True)
    assert cost_anth_us == pytest.approx(cost_anth_standard * 1.1, abs=1e-5)


# ---------------------------------------------------------------------------
# Test 12: Model Capability Enforcement
# ---------------------------------------------------------------------------
def test_model_capability_enforcement(model_manager):
    # gpt-6-luna does not support reasoning_effort
    luna_meta = model_manager.catalog["gpt-6-luna"]
    req = ChatRequest(
        messages=[{"role": "user", "content": "test"}],
        model_id="gpt-6-luna",
        reasoning_effort="high",
    )
    with pytest.raises(CapabilityNotSupportedError) as exc:
        model_manager.validate_request_governance(req, luna_meta)
    assert "reasoning_effort" in str(exc.value)


# ---------------------------------------------------------------------------
# Test 13: Model Lifecycle Updates
# ---------------------------------------------------------------------------
def test_model_lifecycle_updates(model_manager):
    # Register retired model
    retired_meta = ModelMetadata(
        model_id="legacy-model-retired",
        provider=ProviderType.OPENAI,
        display_name="Legacy Retired Model",
        lifecycle=ModelLifecycle.RETIRED,
        context_window=8000,
        max_output_tokens=1024,
        pricing=ModelPricing(input_usd_per_m=10.0, cached_input_usd_per_m=1.0, output_usd_per_m=30.0),
    )
    model_manager.register_model(retired_meta)

    req = ChatRequest(messages=[{"role": "user", "content": "test"}], model_id="legacy-model-retired")
    with pytest.raises(ModelManagerError) as exc:
        model_manager.validate_request_governance(req, retired_meta)
    assert "retired" in str(exc.value).lower()


# ---------------------------------------------------------------------------
# Test 14: Voice-Tier Restrictions & Unverified Model Blocking
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_voice_tier_restrictions(model_manager):
    # 1. Advanced reasoning model rejected for voice
    req_opus_voice = ChatRequest(
        messages=[{"role": "user", "content": "Voice turn"}],
        model_id="claude-opus-5",
        is_voice=True,
    )
    with pytest.raises(VoiceTierPolicyViolationError) as exc:
        await model_manager.execute_chat_with_fallback(req_opus_voice)
    assert "not certified for real-time voice interactions" in str(exc.value)

    # 2. Qwen3.8-27B explicitly unverified and rejected for voice without testing
    req_qwen_voice = ChatRequest(
        messages=[{"role": "user", "content": "Voice turn"}],
        model_id="qwen3.8-27b",
        is_voice=True,
    )
    with pytest.raises(VoiceTierPolicyViolationError) as exc:
        await model_manager.execute_chat_with_fallback(req_qwen_voice)
    assert "qwen3.8-27b" in str(exc.value)

    # 3. Certified low-latency voice model accepted
    req_luna_voice = ChatRequest(
        messages=[{"role": "user", "content": "Voice turn"}],
        model_id="gpt-6-luna",
        is_voice=True,
    )
    resp = await model_manager.execute_chat_with_fallback(req_luna_voice)
    assert resp.model_id == "gpt-6-luna"


# ---------------------------------------------------------------------------
# Test 15: Invalid Provider Responses
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_invalid_provider_response_handling(model_manager):
    adapter = MockProviderAdapter()
    adapter.fail_with_invalid_json = True
    model_manager.register_adapter(ProviderType.OPENAI, adapter)

    # Fallback to working Anthropic adapter
    working_adapter = MockProviderAdapter()
    working_adapter.custom_reply_text = "Recovered from corrupted JSON"
    model_manager.register_adapter(ProviderType.ANTHROPIC, working_adapter)

    req = ChatRequest(messages=[{"role": "user", "content": "test"}], model_id="gpt-6.1-sol")
    resp = await model_manager.execute_chat_with_fallback(req, fallback_candidates=["claude-sonnet-5"])
    assert resp.content == "Recovered from corrupted JSON"
    assert resp.model_id == "claude-sonnet-5"


# ---------------------------------------------------------------------------
# Test 16: Provider Unavailability (All Fallbacks Exhausted)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_provider_unavailability_all_exhausted(model_manager):
    failing_adapter = MockProviderAdapter()
    failing_adapter.fail_with_500 = True
    for prov in ProviderType:
        model_manager.register_adapter(prov, failing_adapter)

    req = ChatRequest(messages=[{"role": "user", "content": "test"}], model_id="gpt-6.1-sol")
    with pytest.raises(AllProvidersUnavailableError) as exc:
        await model_manager.execute_chat_with_fallback(
            req, fallback_candidates=["claude-opus-5", "kimi-k3", "qwen3.8-max"]
        )
    assert "All candidate models exhausted" in str(exc.value)


# ---------------------------------------------------------------------------
# Test 17: Tool Dispatch State Machine Integration (In-Memory)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_execute_tool_call_lifecycle_in_memory(model_manager):
    """Validates dispatch of tool call through execute_tool_call and duplicate prevention."""
    executed = []

    def dummy_tool(query: str):
        executed.append(query)
        return {"items": [f"Result for {query}"]}

    tool_call = ToolCall(id="tc_weather_001", name="dummy_tool", arguments={"query": "Berlin"})
    res = await model_manager.execute_tool_call("tenant_test", tool_call, dummy_tool)
    assert res["status"] == "COMMITTED"
    assert res["result"]["items"] == ["Result for Berlin"]
    assert executed == ["Berlin"]

    # Re-executing identical tool call ID must raise DuplicateToolExecutionError
    with pytest.raises(DuplicateToolExecutionError):
        await model_manager.execute_tool_call("tenant_test", tool_call, dummy_tool)
    assert len(executed) == 1


# ---------------------------------------------------------------------------
# Test 18: Tool Execution with Human Approval Guard
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_execute_tool_call_with_human_approval(model_manager):
    """Requires approval halts dispatch and returns PENDING_APPROVAL status."""
    tool_call = ToolCall(id="tc_approval_002", name="delete_db", arguments={"target": "prod"})
    res = await model_manager.execute_tool_call("tenant_test", tool_call, lambda target: True, requires_human_approval=True)
    assert res["status"] == "PENDING_APPROVAL"
    assert res["tool_execution_id"] == "tc_approval_002"


# ---------------------------------------------------------------------------
# Test 19: Tool Execution Ambiguous Timeout Detection
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_execute_tool_call_timeout_ambiguous(model_manager):
    """Async tool exceeding timeout is flagged as AmbiguousToolExecutionError."""
    async def slow_tool():
        await asyncio.sleep(1.0)
        return "done"

    tool_call = ToolCall(id="tc_slow_003", name="slow_tool", arguments={})
    with pytest.raises(AmbiguousToolExecutionError):
        await model_manager.execute_tool_call("tenant_test", tool_call, slow_tool, timeout_sec=0.05)
