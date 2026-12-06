"""
Nexus Model Manager: Concrete Provider Adapters and Wire Normalization
Phase 3A.3 Implementation

Normalizes request and response formats, streaming events, tool calls, structured outputs,
token usage, and error states for OpenAI, Anthropic, Moonshot, and Alibaba DashScope.
Uses documented SDK/API wire fixtures without sending live network calls.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
from typing import Any, AsyncGenerator, Dict, List, Optional, Type
from pydantic import BaseModel, ValidationError

try:
    import httpx
except ImportError:
    httpx = None  # type: ignore

from src.core.observability import scrub_sensitive_string

from src.core.model_manager import (
    BaseProviderAdapter,
    ChatRequest,
    ChatResponse,
    ModelLifecycle,
    ModelMetadata,
    ModelPricing,
    ProviderType,
    StreamChunk,
    TokenUsage,
    ToolCall,
    ToolDefinition,
    ModelManagerError,
    ProviderTimeoutError,
    ProviderRateLimitError,
    ProviderResponseError,
    StructuredOutputValidationError,
)

logger = logging.getLogger("nexus.model_adapters")


class ProviderAuthenticationError(ModelManagerError):
    """Raised when provider rejects request due to invalid or expired credentials (HTTP 401)."""
    pass


# ---------------------------------------------------------------------------
# 1. OpenAI Adapter
# ---------------------------------------------------------------------------

class OpenAIAdapter(BaseProviderAdapter):
    """Adapter for OpenAI Developer Platform Chat Completions API."""

    def __init__(self):
        super().__init__(ProviderType.OPENAI)
        self.mock_network_transport = None  # Injected for test simulation

    def normalize_request(self, request: ChatRequest, model_meta: ModelMetadata) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": model_meta.model_id,
            "messages": request.messages,
            "temperature": request.temperature,
            "max_completion_tokens": request.max_tokens,
        }

        # 1. Reasoning effort
        if request.reasoning_effort and model_meta.supports_reasoning_effort:
            payload["reasoning_effort"] = request.reasoning_effort

        # 2. Tool formatting
        if request.tools and model_meta.supports_tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.parameters,
                    },
                }
                for tool in request.tools
            ]

        # 3. Structured Outputs (Strict JSON Schema)
        if request.response_schema and model_meta.supports_structured_output:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": request.response_schema.__name__,
                    "strict": True,
                    "schema": request.response_schema.model_json_schema(),
                },
            }

        return payload

    def normalize_response(self, raw_response: Dict[str, Any], model_meta: ModelMetadata) -> ChatResponse:
        try:
            choices = raw_response.get("choices", [])
            if not choices:
                raise ProviderResponseError("OpenAI response missing 'choices' array")

            choice = choices[0]
            message = choice.get("message", {})
            content = message.get("content") or ""

            # Extract normalized tool calls with strict JSON validation (never silently coerce to {})
            tool_calls: List[ToolCall] = []
            for raw_tc in message.get("tool_calls", []):
                func = raw_tc.get("function", {})
                args_str = func.get("arguments", "{}")
                try:
                    args = json.loads(args_str) if isinstance(args_str, str) else args_str
                except json.JSONDecodeError as je:
                    raise ProviderResponseError(f"Malformed OpenAI tool call arguments JSON: {je}") from je
                if not isinstance(args, dict):
                    raise ProviderResponseError("OpenAI tool call arguments must decode to a JSON object.")
                tool_calls.append(ToolCall(
                    id=raw_tc.get("id", ""),
                    name=func.get("name", ""),
                    arguments=args,
                ))

            # Extract normalized usage
            raw_usage = raw_response.get("usage", {})
            cached_tokens = 0
            prompt_details = raw_usage.get("prompt_tokens_details", {})
            if isinstance(prompt_details, dict):
                cached_tokens = prompt_details.get("cached_tokens", 0)

            usage = TokenUsage(
                prompt_tokens=raw_usage.get("prompt_tokens", 0),
                cached_tokens=cached_tokens,
                completion_tokens=raw_usage.get("completion_tokens", 0),
                total_tokens=raw_usage.get("total_tokens", 0),
            )

            return ChatResponse(
                content=content,
                model_id=model_meta.model_id,
                provider=self.provider_type.value,
                tool_calls=tool_calls,
                usage=usage,
            )
        except Exception as e:
            if isinstance(e, ModelManagerError):
                raise e
            raise ProviderResponseError(f"Failed to normalize OpenAI response: {str(e)}")

    def normalize_stream_chunk(self, raw_chunk: Dict[str, Any]) -> StreamChunk:
        """Parses an OpenAI SSE streaming chunk."""
        choices = raw_chunk.get("choices", [])
        if not choices:
            # Usage-only final chunk in newer OpenAI API
            usage_data = raw_chunk.get("usage")
            if usage_data:
                return StreamChunk(
                    usage=TokenUsage(
                        prompt_tokens=usage_data.get("prompt_tokens", 0),
                        completion_tokens=usage_data.get("completion_tokens", 0),
                        total_tokens=usage_data.get("total_tokens", 0),
                    )
                )
            return StreamChunk()

        delta = choices[0].get("delta", {})
        delta_text = delta.get("content") or ""
        finish_reason = choices[0].get("finish_reason")

        tool_calls: List[ToolCall] = []
        for raw_tc in delta.get("tool_calls", []):
            func = raw_tc.get("function", {})
            tool_calls.append(ToolCall(
                id=raw_tc.get("id", ""),
                name=func.get("name", ""),
                arguments={"delta_args": func.get("arguments", "")},
            ))

        return StreamChunk(
            delta_text=delta_text,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
        )

    def normalize_error(self, status_code: int, error_body: Dict[str, Any]) -> ModelManagerError:
        error_info = error_body.get("error", {})
        msg = error_info.get("message", "Unknown OpenAI API error")
        error_type = error_info.get("type", "")

        if status_code == 401 or "invalid_api_key" in error_type:
            return ProviderAuthenticationError(f"OpenAI Authentication Failed (401): {msg}")
        if status_code == 429 or "rate_limit" in error_type:
            return ProviderRateLimitError(f"OpenAI Rate Limit Exceeded (429): {msg}")
        if status_code in (500, 502, 503):
            return ProviderResponseError(f"OpenAI Server Error ({status_code}): {msg}")
        return ProviderResponseError(f"OpenAI API Error ({status_code}): {msg}")

    async def execute_chat(self, request: ChatRequest, model_meta: ModelMetadata, credential: str) -> ChatResponse:
        if self.mock_network_transport:
            return await self.mock_network_transport(self, request, model_meta, credential)
        raise NotImplementedError("Live external requests prohibited. Use mock transport in tests.")

    async def execute_stream(
        self, request: ChatRequest, model_meta: ModelMetadata, credential: str
    ) -> AsyncGenerator[StreamChunk, None]:
        if self.mock_network_transport:
            async for chunk in self.mock_network_transport(self, request, model_meta, credential):
                yield chunk
            return
        raise NotImplementedError("Live external requests prohibited. Use mock transport in tests.")


# ---------------------------------------------------------------------------
# 2. Anthropic Adapter
# ---------------------------------------------------------------------------

class AnthropicAdapter(BaseProviderAdapter):
    """Adapter for Anthropic Messages API."""

    def __init__(self):
        super().__init__(ProviderType.ANTHROPIC)
        self.mock_network_transport = None

    def normalize_request(self, request: ChatRequest, model_meta: ModelMetadata) -> Dict[str, Any]:
        # Anthropic extracts system messages into top-level 'system' parameter
        system_text = ""
        user_assistant_messages: List[Dict[str, Any]] = []

        for msg in request.messages:
            role = msg.get("role")
            content = msg.get("content", "")
            if role == "system":
                system_text += content + "\n"
            else:
                user_assistant_messages.append({"role": role, "content": content})

        payload: Dict[str, Any] = {
            "model": model_meta.model_id,
            "messages": user_assistant_messages,
            "max_tokens": request.max_tokens,
            "temperature": request.temperature,
        }
        if system_text.strip():
            payload["system"] = system_text.strip()

        # Extended Thinking
        if request.reasoning_effort and model_meta.supports_reasoning_effort:
            budget = 4096 if request.reasoning_effort == "high" else 2048
            payload["thinking"] = {"type": "enabled", "budget_tokens": budget}

        # Tools
        if request.tools and model_meta.supports_tools:
            payload["tools"] = [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.parameters,
                }
                for tool in request.tools
            ]

        return payload

    def normalize_response(self, raw_response: Dict[str, Any], model_meta: ModelMetadata) -> ChatResponse:
        try:
            content_blocks = raw_response.get("content", [])
            text_parts = []
            tool_calls: List[ToolCall] = []

            for block in content_blocks:
                b_type = block.get("type")
                if b_type == "text":
                    text_parts.append(block.get("text", ""))
                elif b_type == "tool_use":
                    tool_calls.append(ToolCall(
                        id=block.get("id", ""),
                        name=block.get("name", ""),
                        arguments=block.get("input", {}),
                    ))

            raw_usage = raw_response.get("usage", {})
            in_tokens = raw_usage.get("input_tokens", 0)
            cached_read = raw_usage.get("cache_read_input_tokens", 0)
            out_tokens = raw_usage.get("output_tokens", 0)

            usage = TokenUsage(
                prompt_tokens=in_tokens,
                cached_tokens=cached_read,
                completion_tokens=out_tokens,
                total_tokens=in_tokens + out_tokens,
            )

            return ChatResponse(
                content="".join(text_parts),
                model_id=model_meta.model_id,
                provider=self.provider_type.value,
                tool_calls=tool_calls,
                usage=usage,
            )
        except Exception as e:
            if isinstance(e, ModelManagerError):
                raise e
            raise ProviderResponseError(f"Failed to normalize Anthropic response: {str(e)}")

    def normalize_stream_chunk(self, raw_event: Dict[str, Any]) -> StreamChunk:
        """Parses an Anthropic SSE event chunk."""
        event_type = raw_event.get("type")

        if event_type == "content_block_delta":
            delta = raw_event.get("delta", {})
            if delta.get("type") == "text_delta":
                return StreamChunk(delta_text=delta.get("text", ""))
        elif event_type == "message_delta":
            delta = raw_event.get("delta", {})
            stop_reason = delta.get("stop_reason")
            raw_usage = raw_event.get("usage", {})
            return StreamChunk(
                finish_reason=stop_reason,
                usage=TokenUsage(completion_tokens=raw_usage.get("output_tokens", 0)),
            )

        return StreamChunk()

    def normalize_error(self, status_code: int, error_body: Dict[str, Any]) -> ModelManagerError:
        error_info = error_body.get("error", {})
        msg = error_info.get("message", "Unknown Anthropic API error")
        error_type = error_info.get("type", "")

        if status_code == 401 or "authentication_error" in error_type:
            return ProviderAuthenticationError(f"Anthropic Authentication Failed (401): {msg}")
        if status_code == 429 or "rate_limit_error" in error_type:
            return ProviderRateLimitError(f"Anthropic Rate Limit Exceeded (429): {msg}")
        if status_code in (500, 502, 529):
            return ProviderResponseError(f"Anthropic Server Overloaded ({status_code}): {msg}")
        return ProviderResponseError(f"Anthropic API Error ({status_code}): {msg}")

    async def execute_chat(self, request: ChatRequest, model_meta: ModelMetadata, credential: str) -> ChatResponse:
        if self.mock_network_transport:
            return await self.mock_network_transport(self, request, model_meta, credential)
        raise NotImplementedError("Live external requests prohibited. Use mock transport in tests.")

    async def execute_stream(
        self, request: ChatRequest, model_meta: ModelMetadata, credential: str
    ) -> AsyncGenerator[StreamChunk, None]:
        if self.mock_network_transport:
            async for chunk in self.mock_network_transport(self, request, model_meta, credential):
                yield chunk
            return
        raise NotImplementedError("Live external requests prohibited. Use mock transport in tests.")


# 3. Moonshot Adapter
# ---------------------------------------------------------------------------

class MoonshotAdapter(BaseProviderAdapter):
    """Adapter for Moonshot AI Kimi API (OpenAI-compatible wire protocol with 1M context)."""

    def __init__(self):
        super().__init__(ProviderType.MOONSHOT)
        self.mock_network_transport = None

    def normalize_request(self, request: ChatRequest, model_meta: ModelMetadata) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": model_meta.model_id,
            "messages": request.messages,
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
        }
        if request.tools and model_meta.supports_tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.parameters,
                    },
                }
                for tool in request.tools
            ]
        return payload

    def normalize_response(self, raw_response: Dict[str, Any], model_meta: ModelMetadata) -> ChatResponse:
        choices = raw_response.get("choices", [])
        if not choices:
            raise ProviderResponseError("Moonshot response missing 'choices'")
        message = choices[0].get("message", {})
        content = message.get("content") or ""

        tool_calls: List[ToolCall] = []
        for raw_tc in message.get("tool_calls", []):
            func = raw_tc.get("function", {})
            args_str = func.get("arguments", "{}")
            try:
                args = json.loads(args_str) if isinstance(args_str, str) else args_str
            except json.JSONDecodeError as je:
                raise ProviderResponseError(f"Malformed Moonshot tool arguments JSON: {je}") from je
            if not isinstance(args, dict):
                raise ProviderResponseError("Moonshot tool arguments must decode to a JSON object.")
            tool_calls.append(ToolCall(
                id=raw_tc.get("id", ""),
                name=func.get("name", ""),
                arguments=args,
            ))

        raw_usage = raw_response.get("usage", {})
        prompt_tokens = raw_usage.get("prompt_tokens", 0)
        completion_tokens = raw_usage.get("completion_tokens", 0)
        cached_tokens = raw_usage.get("cached_tokens", 0)

        usage = TokenUsage(
            prompt_tokens=prompt_tokens,
            cached_tokens=cached_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        )

        return ChatResponse(
            content=content,
            model_id=model_meta.model_id,
            provider=self.provider_type.value,
            tool_calls=tool_calls,
            usage=usage,
        )

    def normalize_error(self, status_code: int, error_body: Dict[str, Any]) -> ModelManagerError:
        error_info = error_body.get("error", {})
        msg = error_info.get("message", "Moonshot error")
        if status_code == 401:
            return ProviderAuthenticationError(f"Moonshot Authentication Failed (401): {msg}")
        if status_code == 429:
            return ProviderRateLimitError(f"Moonshot Rate Limit Exceeded (429): {msg}")
        return ProviderResponseError(f"Moonshot API Error ({status_code}): {msg}")

    async def execute_chat(self, request: ChatRequest, model_meta: ModelMetadata, credential: str) -> ChatResponse:
        if self.mock_network_transport:
            return await self.mock_network_transport(self, request, model_meta, credential)
        raise NotImplementedError("Live external requests prohibited. Use mock transport in tests.")

    async def execute_stream(
        self, request: ChatRequest, model_meta: ModelMetadata, credential: str
    ) -> AsyncGenerator[StreamChunk, None]:
        if self.mock_network_transport:
            async for chunk in self.mock_network_transport(self, request, model_meta, credential):
                yield chunk
            return
        raise NotImplementedError("Live external requests prohibited. Use mock transport in tests.")

    def normalize_stream_chunk(self, raw_chunk: Dict[str, Any]) -> StreamChunk:
        output = raw_chunk.get("output", {})
        choices = output.get("choices", [])
        if not choices:
            return StreamChunk()
        msg = choices[0].get("message", {})
        return StreamChunk(
            delta_text=msg.get("content") or "",
            finish_reason=choices[0].get("finish_reason"),
        )


# ---------------------------------------------------------------------------
# 4. Alibaba Adapter
# ---------------------------------------------------------------------------

class AlibabaAdapter(BaseProviderAdapter):
    """Adapter for Alibaba Cloud Model Studio (DashScope Qwen API)."""

    def __init__(self):
        super().__init__(ProviderType.ALIBABA)
        self.mock_network_transport = None

    def normalize_request(self, request: ChatRequest, model_meta: ModelMetadata) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": model_meta.model_id,
            "input": {"messages": request.messages},
            "parameters": {
                "temperature": request.temperature,
                "max_tokens": request.max_tokens,
                "result_format": "message",
            },
        }

        # Thinking tokens for Qwen Max / 27B
        if request.reasoning_effort and model_meta.supports_reasoning_effort:
            payload["parameters"]["enable_thinking"] = True

        if request.tools and model_meta.supports_tools:
            payload["parameters"]["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.parameters,
                    },
                }
                for tool in request.tools
            ]

        return payload

    def normalize_response(self, raw_response: Dict[str, Any], model_meta: ModelMetadata) -> ChatResponse:
        output = raw_response.get("output", {})
        choices = output.get("choices", [])
        if not choices:
            raise ProviderResponseError("Alibaba DashScope response missing 'output.choices'")

        message = choices[0].get("message", {})
        content = message.get("content") or ""

        # Strip or separate thinking tokens if present in content (<think>...</think>)
        if "<think>" in content and "</think>" in content:
            content = content.split("</think>")[-1].strip()

        tool_calls: List[ToolCall] = []
        for raw_tc in message.get("tool_calls", []):
            func = raw_tc.get("function", {})
            args_str = func.get("arguments", "{}")
            try:
                args = json.loads(args_str) if isinstance(args_str, str) else args_str
            except json.JSONDecodeError as je:
                raise ProviderResponseError(f"Malformed Alibaba tool arguments JSON: {je}") from je
            if not isinstance(args, dict):
                raise ProviderResponseError("Alibaba tool arguments must decode to a JSON object.")
            tool_calls.append(ToolCall(
                id=raw_tc.get("id", ""),
                name=func.get("name", ""),
                arguments=args,
            ))

        raw_usage = raw_response.get("usage", {})
        input_tokens = raw_usage.get("input_tokens", 0)
        output_tokens = raw_usage.get("output_tokens", 0)
        cached_tokens = raw_usage.get("cached_tokens", 0)

        usage = TokenUsage(
            prompt_tokens=input_tokens,
            cached_tokens=cached_tokens,
            completion_tokens=output_tokens,
            total_tokens=raw_usage.get("total_tokens", input_tokens + output_tokens),
        )

        return ChatResponse(
            content=content,
            model_id=model_meta.model_id,
            provider=self.provider_type.value,
            tool_calls=tool_calls,
            usage=usage,
        )

    def normalize_error(self, status_code: int, error_body: Dict[str, Any]) -> ModelManagerError:
        msg = error_body.get("message") or error_body.get("code") or "Alibaba DashScope error"
        if status_code == 401 or "InvalidApiKey" in msg:
            return ProviderAuthenticationError(f"Alibaba Authentication Failed (401): {msg}")
        if status_code == 429 or "Throttling" in msg:
            return ProviderRateLimitError(f"Alibaba Rate Limit Exceeded (429): {msg}")
        return ProviderResponseError(f"Alibaba DashScope Error ({status_code}): {msg}")

    async def execute_chat(self, request: ChatRequest, model_meta: ModelMetadata, credential: str) -> ChatResponse:
        if self.mock_network_transport:
            return await self.mock_network_transport(self, request, model_meta, credential)
        raise NotImplementedError("Live external requests prohibited. Use mock transport in tests.")

    async def execute_stream(
        self, request: ChatRequest, model_meta: ModelMetadata, credential: str
    ) -> AsyncGenerator[StreamChunk, None]:
        if self.mock_network_transport:
            async for chunk in self.mock_network_transport(self, request, model_meta, credential):
                yield chunk
            return
        raise NotImplementedError("Live external requests prohibited. Use mock transport in tests.")

    def normalize_stream_chunk(self, raw_chunk: Dict[str, Any]) -> StreamChunk:
        output = raw_chunk.get("output", {})
        choices = output.get("choices", [])
        if not choices:
            return StreamChunk()
        msg = choices[0].get("message", {})
        return StreamChunk(
            delta_text=msg.get("content") or "",
            finish_reason=choices[0].get("finish_reason"),
        )


# ---------------------------------------------------------------------------
# 5. OpenRouter Primary Gateway Adapter (Phase 3B.2 P0.3 / DEC-008)
# ---------------------------------------------------------------------------

class OpenRouterAdapter(BaseProviderAdapter):
    """
    Production HTTP/SSE adapter for OpenRouter Chat Completions API (https://openrouter.ai/api/v1).

    Features:
    - Pooled async httpx.AsyncClient with injectable `http_transport` for offline/mocked tests.
    - Explicit request ID tracking, timeouts, cancellation cleanup, retry-after / error normalization.
    - Strict tool-call JSON validation (never coerces invalid JSON to {}).
    - Opaque `reasoning_details` preservation across multi-turn continuations (never exposed in
      user-visible `content`, logs, or exceptions).
    - Separate `fetch_models_catalogue` method decoupled from runtime inference.
    """

    DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        timeout_sec: float = 30.0,
        connect_timeout_sec: float = 5.0,
        http_transport: Optional[Any] = None,
        http_client: Optional[Any] = None,
        app_referer: str = "https://nexusagent.io",
        app_title: str = "Nexus Agent Platform",
        max_retries: int = 2,
        retry_base_delay_sec: float = 0.25,
        max_retry_delay_sec: float = 5.0,
    ):
        super().__init__(ProviderType.OPENROUTER)
        self.base_url = base_url.rstrip("/")
        self.timeout_sec = float(timeout_sec)
        self.connect_timeout_sec = float(connect_timeout_sec)
        self.http_transport = http_transport
        self._http_client = http_client
        self.mock_network_transport = None
        self.app_referer = app_referer
        self.app_title = app_title
        self.max_retries = max(0, int(max_retries))
        self.retry_base_delay_sec = max(0.0, float(retry_base_delay_sec))
        self.max_retry_delay_sec = max(0.0, float(max_retry_delay_sec))

    _MAX_RESPONSE_BYTES = 2 * 1024 * 1024
    _MAX_ERROR_BYTES = 64 * 1024
    _MAX_STREAM_BYTES = 4 * 1024 * 1024
    _MAX_CATALOGUE_BYTES = 16 * 1024 * 1024

    def _build_client(self) -> Any:
        if self._http_client is not None:
            if getattr(self._http_client, "follow_redirects", None) is True:
                raise ProviderResponseError(
                    "Injected OpenRouter http_client must not follow redirects."
                )
            return self._http_client
        if httpx is None:
            raise ImportError("httpx package is required for OpenRouterAdapter.")
        timeout = httpx.Timeout(timeout=self.timeout_sec, connect=self.connect_timeout_sec)
        limits = httpx.Limits(max_connections=100, max_keepalive_connections=20)
        return httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout,
            limits=limits,
            transport=self.http_transport,
            follow_redirects=False,
        )

    @staticmethod
    def _validate_no_redirect(resp: Any) -> None:
        if getattr(resp, "history", None) or (300 <= getattr(resp, "status_code", 200) < 400):
            raise ProviderResponseError("OpenRouter redirects are prohibited.")

    @staticmethod
    async def _read_bounded_bytes(resp: Any, max_bytes: int, context_label: str) -> bytes:
        headers = getattr(resp, "headers", None)
        if headers is not None:
            cl = headers.get("content-length") or headers.get("Content-Length")
            if cl is not None:
                try:
                    if int(cl) > max_bytes:
                        raise ProviderResponseError(
                            f"OpenRouter {context_label} exceeded {max_bytes} bytes limit."
                        )
                except ValueError:
                    pass
        if hasattr(resp, "aiter_bytes"):
            chunks: List[bytes] = []
            total = 0
            try:
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise ProviderResponseError(
                            f"OpenRouter {context_label} exceeded {max_bytes} bytes limit."
                        )
                    chunks.append(chunk)
            finally:
                if hasattr(resp, "aclose"):
                    await resp.aclose()
            return b"".join(chunks)
        content = getattr(resp, "content", None)
        if isinstance(content, (bytes, bytearray)):
            if len(content) > max_bytes:
                raise ProviderResponseError(
                    f"OpenRouter {context_label} exceeded {max_bytes} bytes limit."
                )
            return bytes(content)
        text = getattr(resp, "text", None)
        if isinstance(text, str):
            raw = text.encode("utf-8")
            if len(raw) > max_bytes:
                raise ProviderResponseError(
                    f"OpenRouter {context_label} exceeded {max_bytes} bytes limit."
                )
            return raw
        return json.dumps(resp.json()).encode("utf-8")

    def _headers(self, credential: str, request_id: Optional[str] = None) -> Dict[str, str]:
        headers = {
            "Authorization": f"Bearer {credential}",
            "Content-Type": "application/json",
            "HTTP-Referer": self.app_referer,
            "X-Title": self.app_title,
        }
        if request_id:
            headers["X-Request-Id"] = request_id
        return headers

    def normalize_request(
        self, request: ChatRequest, model_meta: ModelMetadata, stream: bool = False
    ) -> Dict[str, Any]:
        # Preserve assistant tool_calls, message order, and opaque `reasoning_details` verbatim
        sanitized_messages: List[Dict[str, Any]] = []
        for msg in request.messages:
            entry: Dict[str, Any] = {"role": msg["role"]}
            if "content" in msg:
                entry["content"] = msg["content"]
            if "name" in msg:
                entry["name"] = msg["name"]
            if "tool_call_id" in msg:
                entry["tool_call_id"] = msg["tool_call_id"]
            if "tool_calls" in msg:
                entry["tool_calls"] = msg["tool_calls"]
            if msg.get("role") == "assistant" and "reasoning_details" in msg and msg["reasoning_details"] is not None:
                entry["reasoning_details"] = msg["reasoning_details"]
            sanitized_messages.append(entry)

        payload: Dict[str, Any] = {
            "model": model_meta.model_id,
            "messages": sanitized_messages,
            "temperature": request.temperature,
            "max_tokens": min(request.max_tokens, model_meta.max_output_tokens),
            "stream": stream,
        }
        if stream:
            payload["stream_options"] = {"include_usage": True}

        if request.reasoning_effort and model_meta.supports_reasoning_effort:
            payload["reasoning"] = {"effort": request.reasoning_effort}

        if request.tools and model_meta.supports_tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.parameters,
                    },
                }
                for tool in request.tools
            ]

        if request.response_schema and model_meta.supports_structured_output:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": request.response_schema.__name__,
                    "strict": True,
                    "schema": request.response_schema.model_json_schema(),
                },
            }

        return payload

    def normalize_response(self, raw_response: Dict[str, Any], model_meta: ModelMetadata) -> ChatResponse:
        choices = raw_response.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ProviderResponseError("OpenRouter response missing non-empty 'choices' array.")

        message = choices[0].get("message") or {}
        content = message.get("content") or ""
        # Preserve reasoning_details opaquely; never concatenate it into visible `content`.
        reasoning_details = message.get("reasoning_details")

        tool_calls: List[ToolCall] = []
        for raw_tc in message.get("tool_calls") or []:
            func = raw_tc.get("function") or {}
            tc_name = func.get("name", "")
            args_raw = func.get("arguments", "{}")
            try:
                args = json.loads(args_raw) if isinstance(args_raw, str) else args_raw
            except json.JSONDecodeError as je:
                raise ProviderResponseError(f"Malformed OpenRouter tool arguments JSON for '{tc_name}': {je}") from je
            if not isinstance(args, dict):
                raise ProviderResponseError(f"OpenRouter tool arguments for '{tc_name}' must decode to a JSON object.")
            tool_calls.append(ToolCall(id=raw_tc.get("id", ""), name=tc_name, arguments=args))

        raw_usage = raw_response.get("usage")
        if raw_usage is None:
            usage_obj = TokenUsage(
                prompt_tokens=0,
                cached_tokens=0,
                completion_tokens=0,
                total_tokens=0,
                usage_present=False,
                usage_malformed=False,
                raw_usage=None,
            )
        elif not isinstance(raw_usage, dict):
            usage_obj = TokenUsage(
                prompt_tokens=0,
                cached_tokens=0,
                completion_tokens=0,
                total_tokens=0,
                usage_present=True,
                usage_malformed=True,
                raw_usage=None,
            )
        else:
            p_raw = raw_usage.get("prompt_tokens")
            c_raw = raw_usage.get("completion_tokens")
            t_raw = raw_usage.get("total_tokens")
            valid_counts = (
                isinstance(p_raw, int)
                and not isinstance(p_raw, bool)
                and p_raw >= 0
                and isinstance(c_raw, int)
                and not isinstance(c_raw, bool)
                and c_raw >= 0
                and (t_raw is None or (isinstance(t_raw, int) and not isinstance(t_raw, bool) and t_raw >= 0))
            )
            if not valid_counts:
                usage_obj = TokenUsage(
                    prompt_tokens=0,
                    cached_tokens=0,
                    completion_tokens=0,
                    total_tokens=0,
                    usage_present=True,
                    usage_malformed=True,
                    raw_usage=dict(raw_usage),
                )
            else:
                prompt_details = raw_usage.get("prompt_tokens_details") or {}
                cached_tokens = int(prompt_details.get("cached_tokens", 0) or 0) if isinstance(prompt_details, dict) else 0
                total_tokens = int(t_raw) if t_raw is not None else (p_raw + c_raw)
                usage_obj = TokenUsage(
                    prompt_tokens=p_raw,
                    cached_tokens=cached_tokens,
                    completion_tokens=c_raw,
                    total_tokens=total_tokens,
                    usage_present=True,
                    usage_malformed=False,
                    raw_usage=dict(raw_usage),
                )

        return ChatResponse(
            content=content,
            model_id=model_meta.model_id,
            provider=self.provider_type.value,
            tool_calls=tool_calls,
            usage=usage_obj,
            reasoning_details=reasoning_details,
            response_id=raw_response.get("id"),
            request_id=raw_response.get("id"),
        )

    def normalize_stream_chunk(self, raw_chunk: Dict[str, Any]) -> StreamChunk:
        req_id = raw_chunk.get("id")
        choices = raw_chunk.get("choices") or []
        raw_usage = raw_chunk.get("usage")
        usage_obj: Optional[TokenUsage] = None
        if raw_usage is not None:
            if not isinstance(raw_usage, dict):
                usage_obj = TokenUsage(usage_present=True, usage_malformed=True, raw_usage=None)
            else:
                p_raw = raw_usage.get("prompt_tokens")
                c_raw = raw_usage.get("completion_tokens")
                t_raw = raw_usage.get("total_tokens")
                valid_counts = (
                    isinstance(p_raw, int)
                    and not isinstance(p_raw, bool)
                    and p_raw >= 0
                    and isinstance(c_raw, int)
                    and not isinstance(c_raw, bool)
                    and c_raw >= 0
                    and (t_raw is None or (isinstance(t_raw, int) and not isinstance(t_raw, bool) and t_raw >= 0))
                )
                if not valid_counts:
                    usage_obj = TokenUsage(usage_present=True, usage_malformed=True, raw_usage=dict(raw_usage))
                else:
                    prompt_details = raw_usage.get("prompt_tokens_details") or {}
                    cached = int(prompt_details.get("cached_tokens", 0) or 0) if isinstance(prompt_details, dict) else 0
                    usage_obj = TokenUsage(
                        prompt_tokens=p_raw,
                        cached_tokens=cached,
                        completion_tokens=c_raw,
                        total_tokens=int(t_raw) if t_raw is not None else (p_raw + c_raw),
                        usage_present=True,
                        usage_malformed=False,
                        raw_usage=dict(raw_usage),
                    )

        if not choices:
            return StreamChunk(usage=usage_obj, request_id=req_id)

        delta = choices[0].get("delta") or {}
        delta_text = delta.get("content") or ""
        finish_reason = choices[0].get("finish_reason")
        reasoning_details = delta.get("reasoning_details")

        tool_calls: List[ToolCall] = []
        for raw_tc in delta.get("tool_calls") or []:
            func = raw_tc.get("function") or {}
            tool_calls.append(
                ToolCall(
                    id=raw_tc.get("id", ""),
                    name=func.get("name", ""),
                    arguments={"delta_args": func.get("arguments", "")},
                )
            )

        return StreamChunk(
            delta_text=delta_text,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            usage=usage_obj,
            reasoning_details=reasoning_details,
            request_id=req_id,
        )

    def normalize_error(self, status_code: int, error_body: Any) -> ModelManagerError:
        msg = "Unknown OpenRouter error"
        if isinstance(error_body, dict):
            err_obj = error_body.get("error")
            if isinstance(err_obj, dict):
                msg = str(err_obj.get("message") or msg)
            elif isinstance(error_body.get("message"), str):
                msg = error_body["message"]
        elif isinstance(error_body, str) and error_body.strip():
            msg = error_body
        safe_msg = scrub_sensitive_string(msg)[:300]

        if status_code in (401, 403):
            return ProviderAuthenticationError(f"OpenRouter Authentication Failed ({status_code}): {safe_msg}")
        if status_code == 429:
            return ProviderRateLimitError(f"OpenRouter Rate Limit Exceeded (429): {safe_msg}")
        if status_code in (500, 502, 503, 504):
            return ProviderResponseError(f"OpenRouter Upstream Error ({status_code}): {safe_msg}")
        return ProviderResponseError(f"OpenRouter API Error ({status_code}): {safe_msg}")

    @staticmethod
    def _is_retryable_status(status_code: int) -> bool:
        return status_code == 429 or (500 <= status_code < 600)

    def _compute_retry_delay(self, headers: Any, attempt: int) -> float:
        max_delay = self.max_retry_delay_sec
        if headers is not None:
            raw_ra = headers.get("retry-after") or headers.get("Retry-After")
            if raw_ra is not None:
                try:
                    parsed = float(str(raw_ra).strip())
                    if math.isfinite(parsed) and parsed >= 0.0:
                        return min(parsed, max_delay)
                except (TypeError, ValueError):
                    pass
        backoff = self.retry_base_delay_sec * (2 ** attempt)
        return min(backoff, max_delay)

    async def execute_chat(self, request: ChatRequest, model_meta: ModelMetadata, credential: str) -> ChatResponse:
        if self.mock_network_transport:
            return await self.mock_network_transport(self, request, model_meta, credential)

        payload = self.normalize_request(request, model_meta, stream=False)
        headers = self._headers(credential, request_id=request.request_id)
        owns_client = self._http_client is None
        client = self._build_client()
        max_resp = getattr(self, "max_response_bytes", self._MAX_RESPONSE_BYTES)
        max_err = getattr(self, "max_error_bytes", self._MAX_ERROR_BYTES)
        try:
            for attempt in range(self.max_retries + 1):
                if hasattr(client, "stream"):
                    stream_kwargs: Dict[str, Any] = {"json": payload, "headers": headers}
                    if httpx is not None and isinstance(client, httpx.AsyncClient):
                        stream_kwargs["follow_redirects"] = False
                    async with client.stream("POST", "/chat/completions", **stream_kwargs) as resp:
                        self._validate_no_redirect(resp)
                        if resp.status_code >= 400:
                            raw_err = await self._read_bounded_bytes(resp, max_err, "error response")
                            err_text = raw_err.decode("utf-8", errors="replace")
                            try:
                                err_body = json.loads(err_text)
                            except Exception:
                                err_body = err_text
                            if self._is_retryable_status(resp.status_code) and attempt < self.max_retries:
                                delay = self._compute_retry_delay(getattr(resp, "headers", None), attempt)
                                await asyncio.sleep(delay)
                                continue
                            raise self.normalize_error(resp.status_code, err_body)
                        raw_body = await self._read_bounded_bytes(resp, max_resp, "response")
                        data = json.loads(raw_body.decode("utf-8"))
                        resp_headers = getattr(resp, "headers", None) or {}
                        header_req_id = resp_headers.get("x-request-id") or request.request_id
                else:
                    post_kwargs: Dict[str, Any] = {"json": payload, "headers": headers}
                    if httpx is not None and isinstance(client, httpx.AsyncClient):
                        post_kwargs["follow_redirects"] = False
                    resp = await client.post("/chat/completions", **post_kwargs)
                    self._validate_no_redirect(resp)
                    if resp.status_code >= 400:
                        raw_err = await self._read_bounded_bytes(resp, max_err, "error response")
                        err_text = raw_err.decode("utf-8", errors="replace")
                        try:
                            err_body = json.loads(err_text)
                        except Exception:
                            err_body = err_text
                        if self._is_retryable_status(resp.status_code) and attempt < self.max_retries:
                            delay = self._compute_retry_delay(getattr(resp, "headers", None), attempt)
                            await asyncio.sleep(delay)
                            continue
                        raise self.normalize_error(resp.status_code, err_body)
                    raw_body = await self._read_bounded_bytes(resp, max_resp, "response")
                    data = json.loads(raw_body.decode("utf-8"))
                    resp_headers = getattr(resp, "headers", None) or {}
                    header_req_id = resp_headers.get("x-request-id") or request.request_id
                out = self.normalize_response(data, model_meta)
                if header_req_id:
                    out.request_id = header_req_id
                return out
            raise ProviderResponseError("OpenRouter retry loop exhausted unexpectedly.")
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(f"OpenRouter request timed out after {self.timeout_sec}s: {type(exc).__name__}") from exc
        except httpx.HTTPError as exc:
            raise ProviderResponseError(f"OpenRouter transport failure: {scrub_sensitive_string(str(exc))}") from exc
        finally:
            if owns_client:
                await client.aclose()

    async def execute_stream(
        self, request: ChatRequest, model_meta: ModelMetadata, credential: str
    ) -> AsyncGenerator[StreamChunk, None]:
        if self.mock_network_transport:
            async for chunk in self.mock_network_transport(self, request, model_meta, credential):
                yield chunk
            return

        payload = self.normalize_request(request, model_meta, stream=True)
        headers = self._headers(credential, request_id=request.request_id)
        owns_client = self._http_client is None
        client = self._build_client()
        max_err = getattr(self, "max_error_bytes", self._MAX_ERROR_BYTES)
        max_stream = getattr(self, "max_stream_bytes", self._MAX_STREAM_BYTES)
        try:
            for attempt in range(self.max_retries + 1):
                stream_kwargs: Dict[str, Any] = {"json": payload, "headers": headers}
                if httpx is not None and isinstance(client, httpx.AsyncClient):
                    stream_kwargs["follow_redirects"] = False
                should_retry = False
                retry_delay = 0.0
                async with client.stream("POST", "/chat/completions", **stream_kwargs) as resp:
                    self._validate_no_redirect(resp)
                    if resp.status_code >= 400:
                        raw = await self._read_bounded_bytes(resp, max_err, "stream error response")
                        try:
                            err_body = json.loads(raw.decode("utf-8", errors="replace"))
                        except Exception:
                            err_body = raw.decode("utf-8", errors="replace")
                        if self._is_retryable_status(resp.status_code) and attempt < self.max_retries:
                            should_retry = True
                            retry_delay = self._compute_retry_delay(getattr(resp, "headers", None), attempt)
                        else:
                            raise self.normalize_error(resp.status_code, err_body)
                    else:
                        resp_headers = getattr(resp, "headers", None) or {}
                        cl = resp_headers.get("content-length") or resp_headers.get("Content-Length")
                        if cl is not None:
                            try:
                                if int(cl) > max_stream:
                                    raise ProviderResponseError(
                                        f"OpenRouter stream response exceeded {max_stream} bytes limit."
                                    )
                            except ValueError:
                                pass

                        total_stream_bytes = 0
                        async for line in resp.aiter_lines():
                            total_stream_bytes += len(line.encode("utf-8")) + 1
                            if total_stream_bytes > max_stream:
                                raise ProviderResponseError(
                                    f"OpenRouter stream response exceeded {max_stream} bytes limit."
                                )
                            if not line:
                                continue
                            cleaned = line.strip()
                            if not cleaned.startswith("data:"):
                                continue
                            data_str = cleaned[5:].strip()
                            if data_str == "[DONE]":
                                break
                            try:
                                raw_chunk = json.loads(data_str)
                            except json.JSONDecodeError as je:
                                raise ProviderResponseError(f"Malformed OpenRouter SSE chunk JSON: {je}") from je
                            yield self.normalize_stream_chunk(raw_chunk)
                        return
                if should_retry:
                    await asyncio.sleep(retry_delay)
                    continue
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(f"OpenRouter stream timed out: {type(exc).__name__}") from exc
        except httpx.HTTPError as exc:
            raise ProviderResponseError(f"OpenRouter stream transport failure: {scrub_sensitive_string(str(exc))}") from exc
        finally:
            if owns_client:
                await client.aclose()

    async def fetch_models_catalogue(self, credential: Optional[str] = None) -> List[ModelMetadata]:
        """
        Fetches verified OpenRouter `/models` metadata out-of-band (never during runtime inference).
        Converts OpenRouter per-token string prices to USD per 1M tokens cleanly.
        """
        headers = {"HTTP-Referer": self.app_referer, "X-Title": self.app_title}
        if credential:
            headers["Authorization"] = f"Bearer {credential}"
        owns_client = self._http_client is None
        client = self._build_client()
        max_err = getattr(self, "max_error_bytes", self._MAX_ERROR_BYTES)
        max_cat = getattr(self, "max_catalogue_bytes", self._MAX_CATALOGUE_BYTES)
        try:
            if hasattr(client, "stream"):
                stream_kwargs: Dict[str, Any] = {"headers": headers}
                if httpx is not None and isinstance(client, httpx.AsyncClient):
                    stream_kwargs["follow_redirects"] = False
                async with client.stream("GET", "/models", **stream_kwargs) as resp:
                    self._validate_no_redirect(resp)
                    if resp.status_code >= 400:
                        raw_err = await self._read_bounded_bytes(resp, max_err, "catalogue error response")
                        raise self.normalize_error(resp.status_code, raw_err.decode("utf-8", errors="replace"))
                    raw_body = await self._read_bounded_bytes(resp, max_cat, "catalogue response")
                    raw_list = (json.loads(raw_body.decode("utf-8")) or {}).get("data", [])
            else:
                get_kwargs: Dict[str, Any] = {"headers": headers}
                if httpx is not None and isinstance(client, httpx.AsyncClient):
                    get_kwargs["follow_redirects"] = False
                resp = await client.get("/models", **get_kwargs)
                self._validate_no_redirect(resp)
                if resp.status_code >= 400:
                    raw_err = await self._read_bounded_bytes(resp, max_err, "catalogue error response")
                    raise self.normalize_error(resp.status_code, raw_err.decode("utf-8", errors="replace"))
                raw_body = await self._read_bounded_bytes(resp, max_cat, "catalogue response")
                raw_list = (json.loads(raw_body.decode("utf-8")) or {}).get("data", [])
            models: List[ModelMetadata] = []
            for item in raw_list:
                m_id = item.get("id")
                if not m_id:
                    continue
                pricing_raw = item.get("pricing") or {}
                in_pm = float(pricing_raw.get("prompt", 0) or 0) * 1_000_000.0
                out_pm = float(pricing_raw.get("completion", 0) or 0) * 1_000_000.0
                cache_pm = float(pricing_raw.get("input_cache_read", pricing_raw.get("prompt", 0)) or 0) * 1_000_000.0
                supported_params = set(item.get("supported_parameters") or [])
                arch = item.get("architecture") or {}
                top_prov = item.get("top_provider") or {}
                models.append(
                    ModelMetadata(
                        model_id=m_id,
                        provider=ProviderType.OPENROUTER,
                        display_name=item.get("name", m_id),
                        lifecycle=ModelLifecycle.ACTIVE,
                        context_window=int(item.get("context_length") or 128000),
                        max_output_tokens=int(top_prov.get("max_completion_tokens") or 16384),
                        pricing=ModelPricing(
                            input_usd_per_m=round(in_pm, 6),
                            cached_input_usd_per_m=round(cache_pm, 6),
                            output_usd_per_m=round(out_pm, 6),
                            official_pricing_url="https://openrouter.ai/api/v1/models",
                        ),
                        supports_streaming=True,
                        supports_tools="tools" in supported_params,
                        supports_structured_output="structured_outputs" in supported_params or "response_format" in supported_params,
                        supports_reasoning_effort="reasoning" in supported_params,
                        is_voice_certified=bool(item.get("nexus_voice_certified", False)),
                        input_modalities=list(arch.get("input_modalities") or ["text"]),
                        output_modalities=list(arch.get("output_modalities") or ["text"]),
                        is_available=True,
                    )
                )
            return models
        finally:
            if owns_client:
                await client.aclose()
