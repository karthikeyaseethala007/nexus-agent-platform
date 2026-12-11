"""
Shared Async WebSocket Transport Abstractions, Error Normalization,
Credential Resolution & Additive Provider Registration (Phase 3C.2).
"""

from __future__ import annotations

import os
from typing import Any, Awaitable, Callable, Dict, Optional, Protocol, Tuple

import websockets

from src.core.observability import scrub_sensitive_string
from src.voice_engine.contracts import AudioEncoding, LicenseStatus, TransportMode
from src.voice_engine.interfaces import (
    SpeechEngineRegistry,
    SpeechProviderFailureError,
    SpeechUnauthorizedError,
    SpeechValidationError,
    StreamingSTTEngine,
    StreamingTTSEngine,
)
from src.voice_engine.qualification_guardrails import (
    GuardrailErrorCode,
    LiveConnectionPermit,
    QualificationGuardrailError,
    ReservationOutcome,
    get_active_live_permit,
    mark_live_permit_dispatched,
    settle_live_permit,
    validate_and_consume_live_permit,
)


class ProviderWebSocketConnection(Protocol):
    """Minimal async WebSocket transport interface injectable in tests."""

    @property
    def is_open(self) -> bool:
        ...

    async def send_text(self, payload: str) -> None:
        ...

    async def send_bytes(self, payload: bytes) -> None:
        ...

    async def recv(self) -> Any:
        ...

    async def close(self) -> None:
        ...


WebSocketConnector = Callable[[str, Dict[str, str], float], Awaitable[ProviderWebSocketConnection]]


class WebsocketsTransportConnection:
    """Thin production wrapper around `websockets` ClientConnection/Protocol."""

    def __init__(self, ws: Any) -> None:
        self._ws = ws
        self._open = True

    @property
    def is_open(self) -> bool:
        if not self._open:
            return False
        closed_attr = getattr(self._ws, "closed", None)
        if closed_attr is not None:
            return not bool(closed_attr)
        close_code = getattr(self._ws, "close_code", None)
        return close_code is None

    async def send_text(self, payload: str) -> None:
        await self._ws.send(payload)

    async def send_bytes(self, payload: bytes) -> None:
        await self._ws.send(payload)

    async def recv(self) -> Any:
        return await self._ws.recv()

    async def close(self) -> None:
        self._open = False
        try:
            await self._ws.close()
        except Exception:
            pass


async def default_websocket_connector(
    url: str,
    headers: Dict[str, str],
    connect_timeout_sec: float,
) -> ProviderWebSocketConnection:
    """
    Default asyncio WebSocket connector sending auth credentials strictly in headers.
    Connector boundary fails closed unless:
    1. Dual env flags (`REAL_PROVIDER_BENCHMARKS_ENABLED` + `NEXUS_PHASE3C4B_LIVE_AUTHORIZED`) are active.
    2. An unconsumed, controller-backed `LiveConnectionPermit` is bound in context and passes
       `validate_and_consume_live_permit` (checking `allow_live_execution=True`, numeric ceiling,
       active budget reservation, expiry, tenant/provider match, and single-use nonce).
    """
    bench_enabled = (os.environ.get("REAL_PROVIDER_BENCHMARKS_ENABLED") or "false").strip().lower() == "true"
    live_authorized = (os.environ.get("NEXUS_PHASE3C4B_LIVE_AUTHORIZED") or "false").strip().lower() == "true"
    if not (bench_enabled and live_authorized):
        raise SpeechUnauthorizedError(
            "Live outbound WebSocket connection blocked: requires both "
            "REAL_PROVIDER_BENCHMARKS_ENABLED=true and NEXUS_PHASE3C4B_LIVE_AUTHORIZED=true."
        )
    permit = get_active_live_permit()
    if permit is None:
        raise SpeechUnauthorizedError(
            "Live outbound WebSocket connection blocked: missing active SandboxGuardrailController permit."
        )
    # Infer provider cleanly from target URL host (fail closed on unrecognized endpoint)
    lowered_url = (url or "").lower()
    if "deepgram.com" in lowered_url:
        inferred_provider = "deepgram"
    elif "cartesia.ai" in lowered_url:
        inferred_provider = "cartesia"
    elif "elevenlabs.io" in lowered_url:
        inferred_provider = "elevenlabs"
    else:
        raise SpeechUnauthorizedError(
            "Live outbound WebSocket connection blocked: unrecognized provider WebSocket target."
        )
    if not permit.consumed:
        validate_and_consume_live_permit(
            permit,
            expected_provider=inferred_provider,
            require_live_locks=True,
        )
    mark_live_permit_dispatched(permit)
    ws = await websockets.connect(
        url,
        additional_headers=headers,
        open_timeout=connect_timeout_sec,
    )
    return WebsocketsTransportConnection(ws)


setattr(default_websocket_connector, "_is_live_ws_connector", True)


async def execute_guarded_ws_connect(
    *,
    connector: WebSocketConnector,
    provider_name: str,
    operation: str,
    tenant_id: str,
    url: str,
    headers: Dict[str, str],
    timeout_sec: float,
    require_guardrail: bool = False,
    transport_mode: Optional[TransportMode] = None,
) -> Tuple[ProviderWebSocketConnection, Optional[LiveConnectionPermit]]:
    """
    Shared fail-closed WebSocket connect wrapper used by Deepgram, Cartesia, and ElevenLabs.
    - When `transport_mode == TransportMode.LIVE`, `connector is default_websocket_connector`, or
      `require_guardrail=True`, validates and atomically consumes a single-use
      `LiveConnectionPermit` BEFORE invoking `connector(...)`.
    - For legacy `INJECTED`/`MOCK` offline calls with `require_guardrail=False` and no bound
      permit, executes the injected connector directly while preserving zero external calls.
    """
    is_live_connector = (
        connector is default_websocket_connector
        and getattr(connector, "_is_live_ws_connector", False) is True
    )
    active_permit = get_active_live_permit()
    must_guard = (
        transport_mode == TransportMode.LIVE
        or is_live_connector
        or require_guardrail
        or active_permit is not None
    )
    consumed_permit: Optional[LiveConnectionPermit] = None
    if must_guard:
        consumed_permit = validate_and_consume_live_permit(
            active_permit,
            expected_provider=provider_name,
            expected_tenant_id=tenant_id,
            expected_operation=operation,
            require_live_locks=(transport_mode == TransportMode.LIVE or is_live_connector),
        )
        mark_live_permit_dispatched(consumed_permit)
    ws = await connector(url, headers, timeout_sec)
    return ws, consumed_permit


def resolve_engine_transport_mode(engine: Any) -> TransportMode:
    """
    Determines actual transport provenance of an STT/TTS engine instance.
    Never promotes injected connectors or mocks to `TransportMode.LIVE`.
    """
    caps = engine.capabilities()
    if caps.is_mock:
        return TransportMode.MOCK
    ws_conn = getattr(engine, "_ws_connector", None)
    if ws_conn is not None:
        if (
            ws_conn is default_websocket_connector
            and getattr(ws_conn, "_is_live_ws_connector", False) is True
        ):
            return TransportMode.LIVE
        return TransportMode.INJECTED
    return TransportMode.INJECTED


def resolve_llm_transport_mode(model_manager: Any, model_id: Optional[str]) -> TransportMode:
    """Determines whether LLM execution runs over live OpenRouter or an injected/mock adapter."""
    if model_manager is None or not model_id:
        return TransportMode.MOCK
    catalog = getattr(model_manager, "catalog", {}) or {}
    meta = catalog.get(model_id)
    if meta is None:
        return TransportMode.INJECTED
    provider = getattr(meta, "provider", None)
    if getattr(provider, "value", None) == "mock":
        return TransportMode.MOCK
    adapters = getattr(model_manager, "adapters", {}) or {}
    adapter = adapters.get(provider)
    if adapter is None:
        return TransportMode.INJECTED
    if adapter.__class__.__name__ == "MockProviderAdapter" or getattr(getattr(adapter, "provider_type", None), "value", None) == "mock":
        return TransportMode.MOCK
    if (
        (adapter.__class__.__name__ == "OpenRouterAdapter" and adapter.__class__.__module__ == "src.core.model_adapters")
        # GuardedOpenRouterAdapter canonical home is src.core.openrouter_accounting
        # (src.voice_engine.openrouter_accounting is a re-export shim), so its
        # __module__ is the core path. Accept both to avoid false INJECTED.
        or (
            adapter.__class__.__name__ == "GuardedOpenRouterAdapter"
            and adapter.__class__.__module__ in ("src.voice_engine.openrouter_accounting", "src.core.openrouter_accounting")
        )
    ):
        if (
            getattr(adapter, "http_transport", None) is not None
            or getattr(adapter, "_http_client", None) is not None
            or getattr(adapter, "mock_network_transport", None) is not None
        ):
            return TransportMode.INJECTED
        return TransportMode.LIVE
    return TransportMode.INJECTED


def aggregate_transport_mode(*modes: TransportMode) -> TransportMode:
    """Conservative rollup: MOCK > INJECTED > LIVE (never elevates non-live to LIVE)."""
    if not modes:
        return TransportMode.MOCK
    if TransportMode.MOCK in modes:
        return TransportMode.MOCK
    if TransportMode.INJECTED in modes:
        return TransportMode.INJECTED
    return TransportMode.LIVE


def resolve_provider_api_key(
    *,
    explicit_key: Optional[str],
    env_var: str,
    provider_name: str,
) -> str:
    """Resolves non-empty API key fail-closed without including secret text in exceptions."""
    resolved = (explicit_key if explicit_key is not None else os.environ.get(env_var) or "").strip()
    if not resolved:
        raise SpeechUnauthorizedError(
            f"Missing credential for provider '{provider_name}' (env '{env_var}' unset)."
        )
    return resolved


def normalize_provider_error(provider_name: str, exc: BaseException) -> SpeechProviderFailureError:
    """Normalizes exception messages through Nexus secret/URL scrubber."""
    safe_msg = scrub_sensitive_string(str(exc))
    return SpeechProviderFailureError(
        f"Provider '{provider_name}' failed ({type(exc).__name__}): {safe_msg}"
    )


def validate_pcm16_output_request(
    *,
    sample_rate: int,
    channels: int,
    encoding: AudioEncoding,
    supported_sample_rates: tuple[int, ...],
    provider_name: str,
) -> None:
    """Explicitly rejects unsupported provider sample rates, channels, or encodings."""
    if encoding != AudioEncoding.PCM_S16LE:
        raise SpeechValidationError(
            f"Provider '{provider_name}' adapter requires PCM_S16LE output encoding (got '{encoding.value}')."
        )
    if channels != 1:
        raise SpeechValidationError(
            f"Provider '{provider_name}' adapter supports mono (channels=1) only (got {channels})."
        )
    if sample_rate not in supported_sample_rates:
        raise SpeechValidationError(
            f"Provider '{provider_name}' does not support sample_rate={sample_rate}; "
            f"supported={supported_sample_rates}."
        )


def register_configured_speech_engines(
    registry: SpeechEngineRegistry,
    *,
    stt_engines: tuple[StreamingSTTEngine, ...] = (),
    tts_engines: tuple[StreamingTTSEngine, ...] = (),
) -> None:
    """
    Additively registers explicitly instantiated speech engines into `SpeechEngineRegistry`.
    Enforces registry licensing/mock gates with zero silent fallback or default mocks.
    """
    for stt in stt_engines:
        registry.register_stt(stt)
    for tts in tts_engines:
        registry.register_tts(tts)
