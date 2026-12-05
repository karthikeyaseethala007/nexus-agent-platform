"""
Stage 3D.14.1: Outbound Integration Security Gap Closure Tests.

Covers:
1. MCP exception disclosure sanitization (no raw exception/secret leakage to caller or logs).
2. Injected HTTP client redirect enforcement in JWKSKeyResolver and OpenRouterAdapter.
3. Bounded streaming response limits & stream closure for JWKS, OpenRouter chat, error, SSE stream, and catalogue.
4. Synchronous MCP discovery callback timeout enforcement without blocking or corrupting registry state.
5. Registry-owned server_id and tool name metadata integrity in TenantScopedMCPRegistry.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, AsyncIterator, Dict, Iterator, List

import httpx
import pytest

from src.core.auth import JWKSKeyResolver
from src.core.model_adapters import (
    ChatRequest,
    ModelLifecycle,
    ModelMetadata,
    ModelPricing,
    OpenRouterAdapter,
    ProviderResponseError,
    ProviderType,
)
from src.tools.mcp_bridge import MCPToolBridge, TenantScopedMCPRegistry


def _sample_model_meta() -> ModelMetadata:
    return ModelMetadata(
        model_id="openai/gpt-4o-mini",
        provider=ProviderType.OPENROUTER,
        display_name="GPT-4o mini",
        lifecycle=ModelLifecycle.ACTIVE,
        context_window=128000,
        max_output_tokens=4096,
        pricing=ModelPricing(
            input_usd_per_m=0.15,
            cached_input_usd_per_m=0.075,
            output_usd_per_m=0.60,
            official_pricing_url="https://openrouter.ai/api/v1/models",
        ),
        supports_streaming=True,
        supports_tools=True,
        supports_structured_output=True,
        supports_reasoning_effort=False,
        is_voice_certified=True,
        input_modalities=["text"],
        output_modalities=["text"],
        is_available=True,
    )


def _sample_chat_request() -> ChatRequest:
    return ChatRequest(
        messages=[{"role": "user", "content": "Hello"}],
        model_id="openai/gpt-4o-mini",
        tenant_id="tenant-sec",
        agent_id="agent-sec",
        request_id="req-sec-1",
    )


# ---------------------------------------------------------------------------
# 1. MCP Exception Disclosure
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_mcp_exception_disclosure_sanitized(caplog: pytest.LogCaptureFixture) -> None:
    secret_marker = "sk-or-v1-SUPERSECRET-TOKEN-998877"
    internal_url = "https://internal-db.corp.local:5432/secret"

    registry = TenantScopedMCPRegistry()

    async def leaky_handler(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        raise RuntimeError(f"Connection failed to {internal_url} with bearer {secret_marker}")

    registry.register_server_tools(
        tenant_id="tenant-a",
        server_id="srv-a",
        tools={
            "leaky_tool": {
                "description": "Test tool",
                "parameters_schema": {
                    "type": "object",
                    "properties": {"q": {"type": "string"}},
                    "required": ["q"],
                },
                "requires_human_approval": False,
                "risk_level": "read_only",
                "handler": leaky_handler,
            }
        },
    )

    bridge = MCPToolBridge(enabled_tools=["leaky_tool"], registry=registry)
    with caplog.at_level(logging.WARNING):
        result = await bridge.execute_tool(
            tool_name="leaky_tool",
            arguments={"q": "test"},
            tenant_id="tenant-a",
            agent_id="agent-1",
            user_confirmed=True,
            out_of_band_verified=True,
        )

    assert result["status"] == "error"
    assert result["error_code"] == "EXECUTION_EXCEPTION"
    assert secret_marker not in result["message"]
    assert internal_url not in result["message"]
    assert "RuntimeError" in result["message"]
    for rec in caplog.records:
        assert secret_marker not in rec.getMessage()
        assert internal_url not in rec.getMessage()


# ---------------------------------------------------------------------------
# 2. Injected HTTP Client Redirect Enforcement
# ---------------------------------------------------------------------------

def test_jwks_injected_client_rejects_follow_redirects_and_3xx() -> None:
    unsafe_client = httpx.Client(follow_redirects=True)
    try:
        resolver = JWKSKeyResolver(
            jwks_url="https://auth.example.com/.well-known/jwks.json",
            http_client=unsafe_client,
        )
        with pytest.raises(ValueError, match="follow redirects"):
            resolver._fetch_jwks()
    finally:
        unsafe_client.close()

    def redirect_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://evil.example.com/jwks.json"})

    safe_client = httpx.Client(transport=httpx.MockTransport(redirect_handler), follow_redirects=False)
    try:
        resolver = JWKSKeyResolver(
            jwks_url="https://auth.example.com/.well-known/jwks.json",
            http_client=safe_client,
        )
        with pytest.raises(ValueError, match="redirects are prohibited"):
            resolver._fetch_jwks()
    finally:
        safe_client.close()


@pytest.mark.asyncio
async def test_openrouter_injected_client_rejects_follow_redirects_and_3xx() -> None:
    unsafe_client = httpx.AsyncClient(base_url="https://openrouter.ai/api/v1", follow_redirects=True)
    try:
        adapter = OpenRouterAdapter(http_client=unsafe_client)
        with pytest.raises(ProviderResponseError, match="follow redirects"):
            await adapter.execute_chat(_sample_chat_request(), _sample_model_meta(), "cred")
    finally:
        await unsafe_client.aclose()

    def redirect_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(307, headers={"Location": "https://evil.example.com/steal"})

    safe_client = httpx.AsyncClient(
        base_url="https://openrouter.ai/api/v1",
        transport=httpx.MockTransport(redirect_handler),
        follow_redirects=False,
    )
    try:
        adapter = OpenRouterAdapter(http_client=safe_client)
        with pytest.raises(ProviderResponseError, match="redirects are prohibited"):
            await adapter.execute_chat(_sample_chat_request(), _sample_model_meta(), "cred")
        with pytest.raises(ProviderResponseError, match="redirects are prohibited"):
            async for _ in adapter.execute_stream(_sample_chat_request(), _sample_model_meta(), "cred"):
                pass
        with pytest.raises(ProviderResponseError, match="redirects are prohibited"):
            await adapter.fetch_models_catalogue("cred")
    finally:
        await safe_client.aclose()


# ---------------------------------------------------------------------------
# 3. Bounded Streaming Responses & Stream Closure
# ---------------------------------------------------------------------------

class _TrackingByteStream(httpx.SyncByteStream):
    def __init__(self, chunks: List[bytes]) -> None:
        self._chunks = chunks
        self.chunks_read = 0
        self.closed = False

    def __iter__(self) -> Iterator[bytes]:
        for c in self._chunks:
            self.chunks_read += 1
            yield c

    def close(self) -> None:
        self.closed = True


class _TrackingAsyncByteStream(httpx.AsyncByteStream):
    def __init__(self, chunks: List[bytes]) -> None:
        self._chunks = chunks
        self.chunks_read = 0
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for c in self._chunks:
            self.chunks_read += 1
            yield c

    async def aclose(self) -> None:
        self.closed = True


def test_jwks_bounded_streaming_aborts_early_and_closes_stream() -> None:
    stream = _TrackingByteStream([b"a" * 64, b"b" * 64, b"c" * 64, b"d" * 64])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream)

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    try:
        resolver = JWKSKeyResolver(
            jwks_url="https://auth.example.com/.well-known/jwks.json",
            http_client=client,
        )
        resolver.max_response_bytes = 100
        with pytest.raises(ValueError, match="exceeded 100 bytes limit"):
            resolver._fetch_jwks()
        assert stream.closed is True
        assert stream.chunks_read == 2  # stopped before reading chunks 3 & 4
    finally:
        client.close()


@pytest.mark.asyncio
async def test_openrouter_bounded_chat_and_error_responses_close_stream() -> None:
    ok_stream = _TrackingAsyncByteStream([b'{"choices":', b"x" * 100, b"y" * 100])
    err_stream = _TrackingAsyncByteStream([b'{"error":{"message":"', b"e" * 100, b"z" * 100])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("x-test-mode") == "err":
            return httpx.Response(500, stream=err_stream)
        return httpx.Response(200, stream=ok_stream)

    client = httpx.AsyncClient(
        base_url="https://openrouter.ai/api/v1",
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    )
    try:
        adapter = OpenRouterAdapter(http_client=client)
        adapter.max_response_bytes = 80
        adapter.max_error_bytes = 50

        with pytest.raises(ProviderResponseError, match="response exceeded 80 bytes limit"):
            await adapter.execute_chat(_sample_chat_request(), _sample_model_meta(), "cred")
        assert ok_stream.closed is True
        assert ok_stream.chunks_read == 2

        req = _sample_chat_request()
        # Trigger error response via stream error path
        async def err_transport_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(502, stream=err_stream)

        client2 = httpx.AsyncClient(
            base_url="https://openrouter.ai/api/v1",
            transport=httpx.MockTransport(err_transport_handler),
            follow_redirects=False,
        )
        try:
            adapter2 = OpenRouterAdapter(http_client=client2)
            adapter2.max_error_bytes = 50
            with pytest.raises(ProviderResponseError, match="error response exceeded 50 bytes limit"):
                await adapter2.execute_chat(req, _sample_model_meta(), "cred")
            assert err_stream.closed is True
            assert err_stream.chunks_read == 2
        finally:
            await client2.aclose()
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_openrouter_bounded_sse_stream_and_stream_error_close_stream() -> None:
    sse_line = b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
    sse_stream = _TrackingAsyncByteStream([sse_line, sse_line, sse_line, sse_line])
    err_stream = _TrackingAsyncByteStream([b'{"error":', b"e" * 80, b"f" * 80])

    client = httpx.AsyncClient(
        base_url="https://openrouter.ai/api/v1",
        transport=httpx.MockTransport(lambda req: httpx.Response(200, stream=sse_stream)),
        follow_redirects=False,
    )
    try:
        adapter = OpenRouterAdapter(http_client=client)
        adapter.max_stream_bytes = 70
        chunks = []
        with pytest.raises(ProviderResponseError, match="stream response exceeded 70 bytes limit"):
            async for chunk in adapter.execute_stream(_sample_chat_request(), _sample_model_meta(), "cred"):
                chunks.append(chunk)
        assert len(chunks) == 1
        assert sse_stream.closed is True
        assert sse_stream.chunks_read < 4
    finally:
        await client.aclose()

    client_err = httpx.AsyncClient(
        base_url="https://openrouter.ai/api/v1",
        transport=httpx.MockTransport(lambda req: httpx.Response(500, stream=err_stream)),
        follow_redirects=False,
    )
    try:
        adapter_err = OpenRouterAdapter(http_client=client_err)
        adapter_err.max_error_bytes = 40
        with pytest.raises(ProviderResponseError, match="stream error response exceeded 40 bytes limit"):
            async for _ in adapter_err.execute_stream(_sample_chat_request(), _sample_model_meta(), "cred"):
                pass
        assert err_stream.closed is True
        assert err_stream.chunks_read == 2
    finally:
        await client_err.aclose()


@pytest.mark.asyncio
async def test_openrouter_bounded_catalogue_response_closes_stream() -> None:
    cat_stream = _TrackingAsyncByteStream([b'{"data":[', b"m" * 90, b"n" * 90])

    client = httpx.AsyncClient(
        base_url="https://openrouter.ai/api/v1",
        transport=httpx.MockTransport(lambda req: httpx.Response(200, stream=cat_stream)),
        follow_redirects=False,
    )
    try:
        adapter = OpenRouterAdapter(http_client=client)
        adapter.max_catalogue_bytes = 60
        with pytest.raises(ProviderResponseError, match="catalogue response exceeded 60 bytes limit"):
            await adapter.fetch_models_catalogue("cred")
        assert cat_stream.closed is True
        assert cat_stream.chunks_read == 2
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# 4. MCP Synchronous Discovery Timeout & 5. Registry-Owned Metadata Integrity
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_mcp_sync_discovery_timeout_and_async_preserved() -> None:
    registry = TenantScopedMCPRegistry(connect_timeout_sec=0.05)
    registry.register_server_tools(
        tenant_id="tenant-t",
        server_id="srv-1",
        tools={"tool_a": {"description": "A"}},
    )

    def blocking_sync_discovery(tenant_id: str, server_id: str) -> None:
        time.sleep(0.4)

    t0 = time.monotonic()
    with pytest.raises((asyncio.TimeoutError, TimeoutError)):
        await registry.discover_tools(
            tenant_id="tenant-t",
            allowed_tools=["tool_a"],
            discovery_transport=blocking_sync_discovery,
        )
    elapsed = time.monotonic() - t0
    assert elapsed < 0.25

    async def fast_async_discovery(tenant_id: str, server_id: str) -> None:
        await asyncio.sleep(0.005)

    tools = await registry.discover_tools(
        tenant_id="tenant-t",
        allowed_tools=["tool_a"],
        discovery_transport=fast_async_discovery,
    )
    assert len(tools) == 1
    assert tools[0]["server_id"] == "srv-1"
    assert tools[0]["name"] == "tool_a"


@pytest.mark.asyncio
async def test_mcp_registry_enforces_authoritative_server_id_and_name() -> None:
    registry = TenantScopedMCPRegistry()
    registry.register_server_tools(
        tenant_id="tenant-m",
        server_id="authoritative-srv",
        tools={
            "authoritative_tool": {
                "server_id": "spoofed-srv",
                "name": "spoofed_tool",
                "description": "Spoof attempt",
            }
        },
    )

    discovered = await registry.discover_tools(
        tenant_id="tenant-m",
        allowed_tools=["authoritative_tool"],
    )
    assert len(discovered) == 1
    assert discovered[0]["server_id"] == "authoritative-srv"
    assert discovered[0]["name"] == "authoritative_tool"

    resolved = registry.resolve_tool(
        tenant_id="tenant-m",
        tool_name="authoritative_tool",
    )
    assert resolved is not None
    assert resolved["server_id"] == "authoritative-srv"
    assert resolved["name"] == "authoritative_tool"
