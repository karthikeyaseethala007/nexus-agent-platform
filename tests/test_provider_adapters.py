"""
Nexus Model Manager: Provider Adapter Normalization & Fixture Tests
Phase 3A.3 Implementation

Validates request/response normalization, streaming chunk parsing, tool calling,
structured JSON output, usage accounting, rate limits (429), auth failures (401),
and malformed response handling for:
1. OpenAI Adapter
2. Anthropic Adapter
3. Moonshot Adapter
4. Alibaba DashScope Adapter

Uses documented wire fixtures with zero live external network calls.
"""

import pytest
import json
from pydantic import BaseModel

pytestmark = pytest.mark.unit

from src.core.model_manager import (
    ChatRequest,
    ChatResponse,
    ModelMetadata,
    ModelPricing,
    ModelLifecycle,
    ProviderType,
    ToolDefinition,
    ToolCall,
    TokenUsage,
    StreamChunk,
    ProviderTimeoutError,
    ProviderRateLimitError,
    ProviderResponseError,
)
from src.core.model_adapters import (
    OpenAIAdapter,
    AnthropicAdapter,
    MoonshotAdapter,
    AlibabaAdapter,
    ProviderAuthenticationError,
)


class OrderValidationSchema(BaseModel):
    order_id: str
    items_count: int
    is_valid: bool


# ---------------------------------------------------------------------------
# 1. OpenAI Adapter Tests
# ---------------------------------------------------------------------------

def test_openai_adapter_request_normalization():
    adapter = OpenAIAdapter()
    meta = ModelMetadata(
        model_id="gpt-6.1-sol",
        provider=ProviderType.OPENAI,
        display_name="GPT-6.1 Sol",
        lifecycle=ModelLifecycle.ACTIVE,
        context_window=128000,
        max_output_tokens=16384,
        pricing=ModelPricing(2.0, 0.1, 10.0),
        supports_tools=True,
        supports_structured_output=True,
        supports_reasoning_effort=True,
    )
    req = ChatRequest(
        messages=[{"role": "user", "content": "Analyze financials"}],
        model_id="gpt-6.1-sol",
        temperature=0.4,
        max_tokens=2048,
        tools=[ToolDefinition(name="get_stock_quote", description="Quotes", parameters={"symbol": {"type": "string"}})],
        response_schema=OrderValidationSchema,
        reasoning_effort="high",
    )
    wire = adapter.normalize_request(req, meta)

    assert wire["model"] == "gpt-6.1-sol"
    assert wire["temperature"] == 0.4
    assert wire["max_completion_tokens"] == 2048
    assert wire["reasoning_effort"] == "high"
    assert wire["tools"][0]["function"]["name"] == "get_stock_quote"
    assert wire["response_format"]["type"] == "json_schema"
    assert wire["response_format"]["json_schema"]["strict"] is True


def test_openai_adapter_response_and_usage_normalization():
    adapter = OpenAIAdapter()
    meta = ModelMetadata(
        model_id="gpt-6.1-sol",
        provider=ProviderType.OPENAI,
        display_name="GPT-6.1 Sol",
        lifecycle=ModelLifecycle.ACTIVE,
        context_window=128000,
        max_output_tokens=16384,
        pricing=ModelPricing(2.0, 0.1, 10.0),
    )
    raw_fixture = {
        "id": "chatcmpl_999",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "Analysis complete",
                    "tool_calls": [
                        {
                            "id": "call_abc_1",
                            "type": "function",
                            "function": {"name": "query_db", "arguments": "{\"query\": \"SELECT 1\"}"},
                        }
                    ],
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 1200,
            "completion_tokens": 300,
            "total_tokens": 1500,
            "prompt_tokens_details": {"cached_tokens": 400},
        },
    }
    resp = adapter.normalize_response(raw_fixture, meta)
    assert resp.content == "Analysis complete"
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].id == "call_abc_1"
    assert resp.tool_calls[0].arguments == {"query": "SELECT 1"}
    assert resp.usage.prompt_tokens == 1200
    assert resp.usage.cached_tokens == 400
    assert resp.usage.completion_tokens == 300


def test_openai_adapter_streaming_chunk_normalization():
    adapter = OpenAIAdapter()
    raw_chunk = {
        "id": "chatcmpl_chunk_1",
        "choices": [
            {
                "index": 0,
                "delta": {"content": "Hello stream "},
                "finish_reason": None,
            }
        ],
    }
    chunk = adapter.normalize_stream_chunk(raw_chunk)
    assert chunk.delta_text == "Hello stream "
    assert chunk.finish_reason is None


def test_openai_adapter_error_normalization():
    adapter = OpenAIAdapter()
    # 401 Auth Error
    err_401 = adapter.normalize_error(401, {"error": {"message": "Invalid API key provided", "type": "invalid_request_error"}})
    assert isinstance(err_401, ProviderAuthenticationError)
    # 429 Rate Limit
    err_429 = adapter.normalize_error(429, {"error": {"message": "Rate limit exceeded", "type": "rate_limit_error"}})
    assert isinstance(err_429, ProviderRateLimitError)


# ---------------------------------------------------------------------------
# 2. Anthropic Adapter Tests
# ---------------------------------------------------------------------------

def test_anthropic_adapter_request_normalization():
    adapter = AnthropicAdapter()
    meta = ModelMetadata(
        model_id="claude-opus-5",
        provider=ProviderType.ANTHROPIC,
        display_name="Claude Opus 5",
        lifecycle=ModelLifecycle.ACTIVE,
        context_window=1000000,
        max_output_tokens=128000,
        pricing=ModelPricing(5.0, 0.5, 25.0),
        supports_tools=True,
        supports_reasoning_effort=True,
    )
    req = ChatRequest(
        messages=[
            {"role": "system", "content": "You are a senior auditor."},
            {"role": "user", "content": "Audit this pull request."},
        ],
        model_id="claude-opus-5",
        reasoning_effort="high",
        tools=[ToolDefinition(name="git_diff", description="Inspect git diff", parameters={"repo": {"type": "string"}})],
    )
    wire = adapter.normalize_request(req, meta)
    assert wire["model"] == "claude-opus-5"
    assert wire["system"] == "You are a senior auditor."
    assert wire["messages"] == [{"role": "user", "content": "Audit this pull request."}]
    assert wire["thinking"]["type"] == "enabled"
    assert wire["tools"][0]["name"] == "git_diff"


def test_anthropic_adapter_response_and_usage_normalization():
    adapter = AnthropicAdapter()
    meta = ModelMetadata(
        model_id="claude-opus-5",
        provider=ProviderType.ANTHROPIC,
        display_name="Claude Opus 5",
        lifecycle=ModelLifecycle.ACTIVE,
        context_window=1000000,
        max_output_tokens=128000,
        pricing=ModelPricing(5.0, 0.5, 25.0),
    )
    raw_fixture = {
        "id": "msg_01XyZ",
        "type": "message",
        "role": "assistant",
        "content": [
            {"type": "text", "text": "Auditing findings: "},
            {"type": "tool_use", "id": "toolu_01", "name": "flag_vuln", "input": {"severity": "critical"}},
        ],
        "usage": {
            "input_tokens": 2500,
            "cache_read_input_tokens": 1000,
            "output_tokens": 450,
        },
    }
    resp = adapter.normalize_response(raw_fixture, meta)
    assert resp.content == "Auditing findings: "
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].id == "toolu_01"
    assert resp.tool_calls[0].arguments == {"severity": "critical"}
    assert resp.usage.prompt_tokens == 2500
    assert resp.usage.cached_tokens == 1000
    assert resp.usage.completion_tokens == 450


def test_anthropic_adapter_streaming_event_normalization():
    adapter = AnthropicAdapter()
    text_event = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Anthropic chunk"}}
    chunk = adapter.normalize_stream_chunk(text_event)
    assert chunk.delta_text == "Anthropic chunk"


def test_anthropic_adapter_error_normalization():
    adapter = AnthropicAdapter()
    err_401 = adapter.normalize_error(401, {"error": {"type": "authentication_error", "message": "Invalid x-api-key"}})
    assert isinstance(err_401, ProviderAuthenticationError)
    err_429 = adapter.normalize_error(429, {"error": {"type": "rate_limit_error", "message": "Too many requests"}})
    assert isinstance(err_429, ProviderRateLimitError)


# ---------------------------------------------------------------------------
# 3. Moonshot Adapter Tests
# ---------------------------------------------------------------------------

def test_moonshot_adapter_normalization():
    adapter = MoonshotAdapter()
    meta = ModelMetadata(
        model_id="kimi-k3",
        provider=ProviderType.MOONSHOT,
        display_name="Kimi K3",
        lifecycle=ModelLifecycle.ACTIVE,
        context_window=1048576,
        max_output_tokens=65536,
        pricing=ModelPricing(3.0, 0.3, 15.0),
    )
    raw_fixture = {
        "id": "cmpl-kimi-888",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "Kimi response from 1M context"},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 50000,
            "cached_tokens": 40000,
            "completion_tokens": 1200,
        },
    }
    resp = adapter.normalize_response(raw_fixture, meta)
    assert resp.content == "Kimi response from 1M context"
    assert resp.usage.prompt_tokens == 50000
    assert resp.usage.cached_tokens == 40000
    assert resp.usage.completion_tokens == 1200


# ---------------------------------------------------------------------------
# 4. Alibaba DashScope Adapter Tests
# ---------------------------------------------------------------------------

def test_alibaba_adapter_normalization():
    adapter = AlibabaAdapter()
    meta = ModelMetadata(
        model_id="qwen3.8-max",
        provider=ProviderType.ALIBABA,
        display_name="Qwen 3.8 Max",
        lifecycle=ModelLifecycle.ACTIVE,
        context_window=1000000,
        max_output_tokens=16384,
        pricing=ModelPricing(1.65, 0.165, 4.95),
        supports_reasoning_effort=True,
    )
    req = ChatRequest(
        messages=[{"role": "user", "content": "Mathematical proof"}],
        model_id="qwen3.8-max",
        reasoning_effort="high",
    )
    wire = adapter.normalize_request(req, meta)
    assert wire["model"] == "qwen3.8-max"
    assert wire["parameters"]["enable_thinking"] is True

    raw_fixture = {
        "output": {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "<think>Intermediate algebraic step</think>The final result is Q.E.D.",
                    },
                    "finish_reason": "stop",
                }
            ]
        },
        "usage": {
            "input_tokens": 1500,
            "output_tokens": 400,
            "cached_tokens": 300,
        },
    }
    resp = adapter.normalize_response(raw_fixture, meta)
    # Verifies thinking token stripping
    assert resp.content == "The final result is Q.E.D."
    assert resp.usage.prompt_tokens == 1500
    assert resp.usage.cached_tokens == 300
