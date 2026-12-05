"""
Phase 3C.4B Step 1: Zero-Cost Provider Qualification Guardrails Test Suite.

Covers all 20 required verification scenarios with an autouse outbound network,
DNS, HTTP, and WebSocket blocker guaranteeing zero paid or external calls occur.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import socket
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

import httpx
import pytest
import websockets

from src.core.model_adapters import OpenRouterAdapter
from src.core.model_manager import ModelManager, ProviderType
from src.voice_engine.benchmark_runner import (
    is_live_benchmark_suite_authorized,
    is_real_provider_benchmark_enabled,
    run_tts_qualification_benchmark,
)
from src.voice_engine.cartesia_adapter import CartesiaStreamingTTS
from src.voice_engine.contracts import (
    AudioInputFrame,
    CancellationContext,
    EngineOperation,
    LicenseStatus,
    SpeechEngineCapabilities,
    SpeechEngineHealth,
    SpeechGenerationChunk,
    SpeechGenerationRequest,
    SpeechRecognitionResult,
    SpeechUsageMetrics,
    TransportMode,
    VoiceEngineConfig,
    VoiceSessionContext,
)
from src.voice_engine.deepgram_adapter import DeepgramStreamingSTT
from src.voice_engine.elevenlabs_adapter import ElevenLabsStreamingTTS
from src.voice_engine.interfaces import (
    SpeechEngineRegistry,
    SpeechUnauthorizedError,
    StreamingSTTEngine,
    StreamingTTSEngine,
)
from src.voice_engine.livekit_worker_integration import StageTimingBreakdown
from src.voice_engine.metrics_exporter import VoiceEngineMetricsExporter
from src.voice_engine.observability import VoiceObservabilityCollector
from src.voice_engine.provider_adapters import (
    aggregate_transport_mode,
    default_websocket_connector,
    resolve_engine_transport_mode,
    resolve_llm_transport_mode,
)
from src.voice_engine.qualification_guardrails import (
    DEFAULT_SANDBOX_MAX_SPEND_USD,
    GuardrailErrorCode,
    QualificationGuardrailError,
    ReservationOutcome,
    SandboxGuardrailConfig,
    SandboxGuardrailController,
    assert_live_execution_authorized,
    validate_credential_mode_preflight,
)
from src.voice_engine.session_manager import NexusVoiceRuntime, VoiceSessionManager


# ---------------------------------------------------------------------------
# Strict Zero-Network Autouse Guard (Scenario #20)
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _block_all_outbound_network(monkeypatch: pytest.MonkeyPatch) -> Dict[str, int]:
    """Blocks DNS resolution, sockets, HTTP clients, and WebSocket dialing."""
    attempts = {"blocked_calls": 0}

    def _deny_network(op: str):
        def _blocker(*args: Any, **kwargs: Any) -> Any:
            attempts["blocked_calls"] += 1
            raise AssertionError(f"Outbound network/DNS operation forbidden in Step 1: {op}")

        return _blocker

    monkeypatch.setattr(socket, "getaddrinfo", _deny_network("socket.getaddrinfo"))
    monkeypatch.setattr(socket, "create_connection", _deny_network("socket.create_connection"))
    monkeypatch.setattr(socket.socket, "connect", _deny_network("socket.socket.connect"))
    monkeypatch.setattr(websockets, "connect", _deny_network("websockets.connect"))
    monkeypatch.setattr(httpx.Client, "send", _deny_network("httpx.Client.send"))
    monkeypatch.setattr(httpx.AsyncClient, "send", _deny_network("httpx.AsyncClient.send"))

    return attempts


# ---------------------------------------------------------------------------
# Fake Injected Transports & Deterministic Engines (Zero Network)
# ---------------------------------------------------------------------------


class _FakeCartesiaWebSocket:
    def __init__(self, *, fail_after_header: bool = False) -> None:
        self.sent_texts: List[str] = []
        self._open = True
        self._fail_after_header = fail_after_header
        pcm = b"\x01\x00" * 480  # 20ms at 24kHz
        self._responses = [
            json.dumps({"type": "chunk", "data": base64.b64encode(pcm).decode("ascii")}),
            json.dumps({"type": "done", "done": True}),
        ]

    @property
    def is_open(self) -> bool:
        return self._open

    async def send_text(self, payload: str) -> None:
        self.sent_texts.append(payload)

    async def send_bytes(self, payload: bytes) -> None:
        pass

    async def recv(self) -> Optional[str | bytes]:
        if self._fail_after_header:
            raise asyncio.TimeoutError("injected upstream timeout")
        if self._responses:
            return self._responses.pop(0)
        return None

    async def close(self) -> None:
        self._open = False


def _make_injected_cartesia(*, fail_after_header: bool = False) -> CartesiaStreamingTTS:
    async def _connector(url: str, headers: Dict[str, str], timeout_sec: float):
        return _FakeCartesiaWebSocket(fail_after_header=fail_after_header)

    return CartesiaStreamingTTS(
        api_key="sandbox-test-fixture-token",
        native_sample_rate=24000,
        ws_connector=_connector,
    )


class _DummyMockSTT(StreamingSTTEngine):
    def capabilities(self) -> SpeechEngineCapabilities:
        return SpeechEngineCapabilities(
            engine_id="mock-stt",
            provider_name="mock-stt",
            is_mock=True,
            license_status=LicenseStatus.CLEARED_FOR_INTERNAL_R_AND_D,
            supported_operations=frozenset({EngineOperation.STREAMING_STT}),
            native_sample_rate=16000,
            supported_sample_rates=(16000,),
        )

    async def open_stream(self, session: VoiceSessionContext, cancellation: CancellationContext) -> None:
        return None

    async def push_frame(self, frame: AudioInputFrame, cancellation: CancellationContext) -> None:
        return None

    async def stream_results(self, session: VoiceSessionContext, cancellation: CancellationContext):
        yield SpeechRecognitionResult(
            tenant_id=session.tenant_id,
            session_id=session.session_id,
            correlation_id=session.correlation_id,
            engine_id="mock-stt",
            sequence=0,
            timestamp_ns=0,
            text="hello",
            is_final=True,
            end_of_turn=True,
            confidence=0.99,
            processing_latency_ms=5.0,
        )

    async def close_stream(self, session: VoiceSessionContext) -> None:
        return None

    async def health(self) -> SpeechEngineHealth:
        return SpeechEngineHealth(healthy=True)


class _DummyMockTTS(StreamingTTSEngine):
    def capabilities(self) -> SpeechEngineCapabilities:
        return SpeechEngineCapabilities(
            engine_id="mock-tts",
            provider_name="mock-tts",
            is_mock=True,
            license_status=LicenseStatus.CLEARED_FOR_INTERNAL_R_AND_D,
            supported_operations=frozenset({EngineOperation.STREAMING_TTS}),
            native_sample_rate=24000,
            supported_sample_rates=(24000,),
        )

    async def synthesize_stream(
        self,
        request: SpeechGenerationRequest,
        session: VoiceSessionContext,
        cancellation: CancellationContext,
    ):
        yield SpeechGenerationChunk(
            tenant_id=session.tenant_id,
            session_id=session.session_id,
            correlation_id=session.correlation_id,
            utterance_id=request.utterance_id,
            engine_id="mock-tts",
            sequence=0,
            timestamp_ns=0,
            audio_bytes=b"\x01\x00" * 480,
            sample_rate=24000,
            is_final=True,
            ttfa_ms=3.0,
            rtf=0.1,
        )

    async def close(self) -> None:
        return None

    async def health(self) -> SpeechEngineHealth:
        return SpeechEngineHealth(healthy=True)


# ---------------------------------------------------------------------------
# Tests 1 - 4: Transport Attribution & Non-Mixing Telemetry
# ---------------------------------------------------------------------------


def test_01_mock_transport_attribution_accuracy() -> None:
    mock_stt = _DummyMockSTT()
    mock_tts = _DummyMockTTS()
    assert resolve_engine_transport_mode(mock_stt) == TransportMode.MOCK
    assert resolve_engine_transport_mode(mock_tts) == TransportMode.MOCK

    metrics = SpeechUsageMetrics(
        tenant_id="tenant-a",
        agent_id="agent-1",
        session_id="sess-1",
        correlation_id="corr-1",
        operation=EngineOperation.STREAMING_TTS,
        engine_id="mock-tts",
        model_id="mock-tts",
        is_mock=True,
        transport_mode=TransportMode.MOCK,
    )
    assert metrics.transport_mode == TransportMode.MOCK

    with pytest.raises(ValueError, match="TransportMode.MOCK"):
        SpeechUsageMetrics(
            tenant_id="tenant-a",
            agent_id="agent-1",
            session_id="sess-1",
            correlation_id="corr-1",
            operation=EngineOperation.STREAMING_TTS,
            engine_id="mock-tts",
            model_id="mock-tts",
            is_mock=True,
            transport_mode=TransportMode.INJECTED,
        )


def test_02_injected_transport_attribution_accuracy() -> None:
    async def _fake_ws(url: str, headers: Dict[str, str], timeout_sec: float):
        return _FakeCartesiaWebSocket()

    dg = DeepgramStreamingSTT(api_key="sandbox-dg", ws_connector=_fake_ws)
    ca = CartesiaStreamingTTS(api_key="sandbox-ca", ws_connector=_fake_ws)
    el = ElevenLabsStreamingTTS(api_key="sandbox-el", ws_connector=_fake_ws)

    assert dg.capabilities().is_mock is False
    assert dg.transport_mode == TransportMode.INJECTED
    assert ca.transport_mode == TransportMode.INJECTED
    assert el.transport_mode == TransportMode.INJECTED

    mm_injected = ModelManager(
        openrouter_http_transport=httpx.MockTransport(lambda req: httpx.Response(200, json={})),
    )
    assert resolve_llm_transport_mode(mm_injected, "openai/gpt-4o-mini") == TransportMode.INJECTED

    assert aggregate_transport_mode(TransportMode.INJECTED, TransportMode.INJECTED) == TransportMode.INJECTED
    assert aggregate_transport_mode(TransportMode.LIVE, TransportMode.INJECTED) == TransportMode.INJECTED
    assert aggregate_transport_mode(TransportMode.LIVE, TransportMode.MOCK) == TransportMode.MOCK


def test_03_live_transport_attribution_accuracy() -> None:
    dg_live = DeepgramStreamingSTT(api_key="sandbox-dg")
    ca_live = CartesiaStreamingTTS(api_key="sandbox-ca")
    el_live = ElevenLabsStreamingTTS(api_key="sandbox-el")

    assert dg_live.transport_mode == TransportMode.LIVE
    assert ca_live.transport_mode == TransportMode.LIVE
    assert el_live.transport_mode == TransportMode.LIVE

    mm_with_real_or = ModelManager()
    assert resolve_llm_transport_mode(mm_with_real_or, "openai/gpt-4o-mini") == TransportMode.LIVE


def test_04_no_false_live_attribution_for_injected_or_spoofed_connectors() -> None:
    async def _spoofed_connector(url: str, headers: Dict[str, str], timeout_sec: float):
        return _FakeCartesiaWebSocket()

    ca = CartesiaStreamingTTS(api_key="sandbox-ca", ws_connector=_spoofed_connector)
    assert ca.capabilities().is_mock is False
    assert ca.transport_mode == TransportMode.INJECTED
    assert ca.transport_mode != TransportMode.LIVE

    # Spoofed OpenRouterAdapter outside src.core.model_adapters must resolve to INJECTED
    FakeOR = type("OpenRouterAdapter", (), {"__module__": "tests.fake_module"})
    mm = ModelManager(register_default_openrouter=False)
    mm.adapters[ProviderType.OPENROUTER] = FakeOR()  # type: ignore[assignment]
    assert resolve_llm_transport_mode(mm, "openai/gpt-4o-mini") == TransportMode.INJECTED

    # Non-mixing collector & bounded metrics labels
    collector = VoiceObservabilityCollector()
    collector.record(
        SpeechUsageMetrics(
            tenant_id="t1",
            agent_id="a1",
            session_id="s-mock",
            correlation_id="c1",
            operation=EngineOperation.STREAMING_TTS,
            engine_id="mock-tts",
            model_id="mock",
            is_mock=True,
            transport_mode=TransportMode.MOCK,
            ttfa_ms=2.0,
        )
    )
    collector.record(
        SpeechUsageMetrics(
            tenant_id="t1",
            agent_id="a1",
            session_id="s-inj",
            correlation_id="c2",
            operation=EngineOperation.STREAMING_TTS,
            engine_id="cartesia-sonic3",
            model_id="cartesia:sonic-3",
            is_mock=False,
            transport_mode=TransportMode.INJECTED,
            ttfa_ms=42.0,
        )
    )
    summary = collector.summary()
    assert summary["transport_mode_counts"] == {"INJECTED": 1, "MOCK": 1}
    assert summary["by_transport_mode"]["MOCK"]["ttfa_ms"].p50 == 2.0
    assert summary["by_transport_mode"]["INJECTED"]["ttfa_ms"].p50 == 42.0

    exporter = VoiceEngineMetricsExporter()
    exporter.record_usage_metrics(
        SpeechUsageMetrics(
            tenant_id="secret-raw-tenant-123",
            agent_id="a1",
            session_id="secret-sess-456",
            correlation_id="c2",
            operation=EngineOperation.STREAMING_TTS,
            engine_id="cartesia-sonic3",
            model_id="cartesia:sonic-3",
            is_mock=False,
            transport_mode=TransportMode.INJECTED,
            ttfa_ms=42.0,
        )
    )
    prom_text = exporter.export_voice_prometheus_text()
    assert 'transport_mode="injected"' in prom_text
    assert "secret-raw-tenant-123" not in prom_text
    assert "secret-sess-456" not in prom_text


# ---------------------------------------------------------------------------
# Tests 5 - 8: Credential-Mode Preflight (Zero Network, No Silent Fallback)
# ---------------------------------------------------------------------------


def test_05_missing_and_invalid_credential_mode_rejected() -> None:
    with pytest.raises(QualificationGuardrailError) as missing_exc:
        validate_credential_mode_preflight(credential_mode=None, providers=("deepgram",))
    assert missing_exc.value.code == GuardrailErrorCode.MISSING_CREDENTIAL_MODE

    with pytest.raises(QualificationGuardrailError) as empty_exc:
        validate_credential_mode_preflight(credential_mode="   ", providers=("cartesia",))
    assert empty_exc.value.code == GuardrailErrorCode.MISSING_CREDENTIAL_MODE

    with pytest.raises(QualificationGuardrailError) as bad_exc:
        validate_credential_mode_preflight(credential_mode="PERSONAL_DEV", providers=("elevenlabs",))
    assert bad_exc.value.code == GuardrailErrorCode.INVALID_CREDENTIAL_MODE


def test_06_central_credential_preflight_pass_and_fail() -> None:
    secret_tok = "sandbox_central_secret_DO_NOT_LEAK_XYZ"
    res = validate_credential_mode_preflight(
        credential_mode="CENTRAL",
        providers=("deepgram", "cartesia", "elevenlabs", "openrouter"),
        central_sources={
            "deepgram": secret_tok,
            "cartesia": "sandbox_cartesia_tok",
            "elevenlabs": "sandbox_el_tok",
            "openrouter": "sandbox_or_tok",
        },
        env_mapping={},
    )
    assert res.passed is True
    assert res.credential_mode == "CENTRAL"
    assert res.network_calls_attempted == 0
    assert secret_tok not in json.dumps(res.model_dump())

    with pytest.raises(QualificationGuardrailError) as prod_exc:
        validate_credential_mode_preflight(
            credential_mode="CENTRAL",
            providers=("deepgram",),
            central_sources={"deepgram": "production-key-marker"},
            env_mapping={},
        )
    assert prod_exc.value.code == GuardrailErrorCode.FORBIDDEN_CREDENTIAL_SOURCE

    with pytest.raises(QualificationGuardrailError) as unconf_exc:
        validate_credential_mode_preflight(
            credential_mode="CENTRAL",
            providers=("deepgram",),
            central_sources={},
            env_mapping={},
        )
    assert unconf_exc.value.code == GuardrailErrorCode.CREDENTIAL_SOURCE_UNCONFIGURED


def test_07_tenant_credential_preflight_pass_and_fail() -> None:
    res = validate_credential_mode_preflight(
        credential_mode="TENANT",
        tenant_id="tenant-sandbox-42",
        providers=("deepgram", "cartesia"),
        tenant_sources={
            "tenant-sandbox-42": {
                "deepgram": "sandbox-tenant-dg",
                "cartesia": "sandbox-tenant-ca",
            }
        },
        env_mapping={},
    )
    assert res.passed is True
    assert res.credential_mode == "TENANT"
    assert res.tenant_id == "tenant-sandbox-42"
    assert res.network_calls_attempted == 0

    with pytest.raises(QualificationGuardrailError) as missing_t:
        validate_credential_mode_preflight(
            credential_mode="TENANT",
            tenant_id="tenant-default",
            providers=("deepgram",),
            tenant_sources={"tenant-default": {"deepgram": "sandbox"}},
            env_mapping={},
        )
    assert missing_t.value.code == GuardrailErrorCode.MISSING_TENANT_ID


def test_08_no_silent_fallback_between_central_and_tenant() -> None:
    with pytest.raises(QualificationGuardrailError) as no_central_fallback:
        validate_credential_mode_preflight(
            credential_mode="CENTRAL",
            tenant_id="tenant-sandbox-42",
            providers=("deepgram",),
            central_sources={},
            tenant_sources={"tenant-sandbox-42": {"deepgram": "sandbox-tenant-dg"}},
            env_mapping={},
        )
    assert no_central_fallback.value.code == GuardrailErrorCode.CREDENTIAL_SOURCE_UNCONFIGURED

    with pytest.raises(QualificationGuardrailError) as no_tenant_fallback:
        validate_credential_mode_preflight(
            credential_mode="TENANT",
            tenant_id="tenant-sandbox-42",
            providers=("deepgram",),
            central_sources={"deepgram": "sandbox-central-dg"},
            tenant_sources={},
            env_mapping={},
        )
    assert no_tenant_fallback.value.code == GuardrailErrorCode.CREDENTIAL_SOURCE_UNCONFIGURED

    with pytest.raises(QualificationGuardrailError) as mismatch:
        validate_credential_mode_preflight(
            credential_mode="CENTRAL",
            tenant_id="tenant-sandbox-42",
            providers=("deepgram",),
            central_sources={"deepgram": "sandbox-central-dg"},
            expected_mode_by_tenant={"tenant-sandbox-42": "TENANT"},
            env_mapping={},
        )
    assert mismatch.value.code == GuardrailErrorCode.INCONSISTENT_CREDENTIAL_CONFIG


# ---------------------------------------------------------------------------
# Tests 9 - 18: Hard Spending, Request, Session, Pricing & Settlement Guards
# ---------------------------------------------------------------------------


def test_09_default_usd_50_cap_enforced() -> None:
    cfg = SandboxGuardrailConfig()
    assert cfg.currency == "USD"
    assert cfg.max_spend_usd == DEFAULT_SANDBOX_MAX_SPEND_USD == 50.0

    ctrl = SandboxGuardrailController(
        config=cfg,
        pricing_usd_per_request={"cartesia": 26.0},
    )
    r1 = ctrl.reserve_request(provider="cartesia", transport_mode=TransportMode.INJECTED)
    assert r1.estimated_cost_usd == 26.0
    with pytest.raises(QualificationGuardrailError) as over:
        ctrl.reserve_request(provider="cartesia", transport_mode=TransportMode.INJECTED)
    assert over.value.code == GuardrailErrorCode.BUDGET_CAP_EXCEEDED


def test_10_lower_user_supplied_cap_enforced() -> None:
    cfg = SandboxGuardrailConfig(max_spend_usd=1.00)
    ctrl = SandboxGuardrailController(
        config=cfg,
        pricing_usd_per_request={"cartesia": 0.45},
    )
    ctrl.reserve_request(provider="cartesia", transport_mode=TransportMode.INJECTED)
    ctrl.reserve_request(provider="cartesia", transport_mode=TransportMode.INJECTED)
    with pytest.raises(QualificationGuardrailError) as over:
        ctrl.reserve_request(provider="cartesia", transport_mode=TransportMode.INJECTED)
    assert over.value.code == GuardrailErrorCode.BUDGET_CAP_EXCEEDED


def test_11_invalid_and_unsupported_budget_config_rejected() -> None:
    with pytest.raises(ValueError, match="exceeds default ceiling"):
        SandboxGuardrailConfig(max_spend_usd=50.01)
    with pytest.raises(ValueError, match="positive finite"):
        SandboxGuardrailConfig(max_spend_usd=0.0)
    with pytest.raises(ValueError, match="positive finite"):
        SandboxGuardrailConfig(max_spend_usd=-5.0)
    with pytest.raises(ValueError, match="positive finite"):
        SandboxGuardrailConfig(max_spend_usd=math.nan)
    with pytest.raises(ValueError, match="Unsupported currency"):
        SandboxGuardrailConfig(currency="EUR", max_spend_usd=10.0)
    with pytest.raises(ValueError, match="max_concurrent_sessions"):
        SandboxGuardrailConfig(max_sessions=1, max_concurrent_sessions=2)


def test_12_max_requests_cap_enforced() -> None:
    ctrl = SandboxGuardrailController(
        config=SandboxGuardrailConfig(max_requests=2, max_prompts=10),
        pricing_usd_per_request={"deepgram": 0.01},
    )
    ctrl.reserve_request(provider="deepgram", transport_mode=TransportMode.INJECTED, is_prompt=False)
    ctrl.reserve_request(provider="deepgram", transport_mode=TransportMode.INJECTED, is_prompt=False)
    with pytest.raises(QualificationGuardrailError) as exc:
        ctrl.reserve_request(provider="deepgram", transport_mode=TransportMode.INJECTED, is_prompt=False)
    assert exc.value.code == GuardrailErrorCode.REQUEST_CAP_EXCEEDED


def test_13_max_prompts_cap_enforced() -> None:
    ctrl = SandboxGuardrailController(
        config=SandboxGuardrailConfig(max_requests=10, max_prompts=1),
        pricing_usd_per_request={"cartesia": 0.01},
    )
    ctrl.reserve_request(provider="cartesia", transport_mode=TransportMode.INJECTED, is_prompt=True)
    with pytest.raises(QualificationGuardrailError) as exc:
        ctrl.reserve_request(provider="cartesia", transport_mode=TransportMode.INJECTED, is_prompt=True)
    assert exc.value.code == GuardrailErrorCode.PROMPT_CAP_EXCEEDED


def test_14_max_sessions_and_concurrent_session_caps_enforced() -> None:
    ctrl = SandboxGuardrailController(
        config=SandboxGuardrailConfig(max_sessions=2, max_concurrent_sessions=1),
    )
    ctrl.acquire_session_slot("sess-1")
    with pytest.raises(QualificationGuardrailError) as conc_exc:
        ctrl.acquire_session_slot("sess-2")
    assert conc_exc.value.code == GuardrailErrorCode.CONCURRENT_SESSION_CAP_EXCEEDED

    ctrl.release_session_slot("sess-1")
    ctrl.acquire_session_slot("sess-2")
    ctrl.release_session_slot("sess-2")

    with pytest.raises(QualificationGuardrailError) as total_exc:
        ctrl.acquire_session_slot("sess-3")
    assert total_exc.value.code == GuardrailErrorCode.SESSION_CAP_EXCEEDED


def test_15_atomic_pre_dispatch_reservation_concurrent_overspend_prevented() -> None:
    ctrl = SandboxGuardrailController(
        config=SandboxGuardrailConfig(max_spend_usd=1.00, max_requests=50, max_prompts=50),
        pricing_usd_per_request={"cartesia": 0.30},
    )

    def _try_reserve(_i: int) -> bool:
        try:
            ctrl.reserve_request(provider="cartesia", transport_mode=TransportMode.INJECTED)
            return True
        except QualificationGuardrailError as exc:
            assert exc.code == GuardrailErrorCode.BUDGET_CAP_EXCEEDED
            return False

    with ThreadPoolExecutor(max_workers=12) as pool:
        outcomes = list(pool.map(_try_reserve, range(20)))

    assert sum(outcomes) == 3  # 3 * 0.30 = 0.90 <= 1.00; 4th = 1.20 blocked
    snap = ctrl.snapshot()
    assert snap["requests_dispatched"] == 3
    assert snap["estimated_reserved_usd"] == pytest.approx(0.90)


@pytest.mark.asyncio
async def test_16_budget_exhaustion_halts_benchmark_execution() -> None:
    tts = _make_injected_cartesia()
    cfg = SandboxGuardrailConfig(max_spend_usd=0.05, max_requests=10, max_prompts=10)
    ctrl = SandboxGuardrailController(config=cfg, pricing_usd_per_request={"cartesia": 0.03})

    with pytest.raises(QualificationGuardrailError) as exc:
        await run_tts_qualification_benchmark(
            engine=tts,
            text_prompts=["first prompt", "second prompt exceeds budget"],
            voice_id="voice-sandbox-1",
            credential_mode="CENTRAL",
            central_sources={"cartesia": "sandbox-cartesia-token"},
            guardrail_controller=ctrl,
            env_mapping={},
        )
    assert exc.value.code == GuardrailErrorCode.BUDGET_CAP_EXCEEDED
    snap = ctrl.snapshot()
    assert snap["requests_dispatched"] == 1
    assert snap["confirmed_provider_spend_usd"] == pytest.approx(0.03)


def test_17_ambiguous_or_timed_out_request_retains_budget_conservatively() -> None:
    ctrl = SandboxGuardrailController(
        config=SandboxGuardrailConfig(max_spend_usd=0.10),
        pricing_usd_per_request={"elevenlabs": 0.04},
    )
    r_timeout = ctrl.reserve_request(provider="elevenlabs", transport_mode=TransportMode.INJECTED)
    ctrl.settle_reservation(r_timeout.reservation_id, outcome=ReservationOutcome.TIMEOUT)

    r_cancel = ctrl.reserve_request(provider="elevenlabs", transport_mode=TransportMode.INJECTED)
    ctrl.settle_reservation(r_cancel.reservation_id, outcome=ReservationOutcome.CANCELLED)

    # 0.04 + 0.04 retained conservatively = 0.08 held, remaining = 0.02 < 0.04 -> next blocked
    with pytest.raises(QualificationGuardrailError) as over:
        ctrl.reserve_request(provider="elevenlabs", transport_mode=TransportMode.INJECTED)
    assert over.value.code == GuardrailErrorCode.BUDGET_CAP_EXCEEDED

    snap = ctrl.snapshot()
    assert snap["retained_ambiguous_usd"] == pytest.approx(0.08)
    assert snap["confirmed_provider_spend_usd"] == 0.0

    # Pre-dispatch failure releases budget safely
    ctrl2 = SandboxGuardrailController(
        config=SandboxGuardrailConfig(max_spend_usd=0.05),
        pricing_usd_per_request={"elevenlabs": 0.04},
    )
    r_pre = ctrl2.reserve_request(provider="elevenlabs", transport_mode=TransportMode.INJECTED)
    ctrl2.settle_reservation(r_pre.reservation_id, outcome=ReservationOutcome.FAILED_BEFORE_DISPATCH)
    r_retry = ctrl2.reserve_request(provider="elevenlabs", transport_mode=TransportMode.INJECTED)
    assert r_retry.status == "RESERVED"


def test_18_unknown_provider_pricing_fails_closed() -> None:
    ctrl = SandboxGuardrailController(
        config=SandboxGuardrailConfig(max_spend_usd=50.0),
        pricing_usd_per_request={"deepgram": 0.01},
    )
    with pytest.raises(QualificationGuardrailError) as exc:
        ctrl.reserve_request(provider="unknown_unpriced_provider", transport_mode=TransportMode.INJECTED)
    assert exc.value.code == GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE


# ---------------------------------------------------------------------------
# Tests 19 - 20: Live Disabled by Default & Zero Outbound Network Proven
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_19_live_provider_execution_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REAL_PROVIDER_BENCHMARKS_ENABLED", raising=False)
    monkeypatch.delenv("NEXUS_PHASE3C4B_LIVE_AUTHORIZED", raising=False)

    assert is_real_provider_benchmark_enabled() is False
    assert is_live_benchmark_suite_authorized() is False

    live_tts = CartesiaStreamingTTS(api_key="sandbox-key")
    assert live_tts.transport_mode == TransportMode.LIVE

    with pytest.raises(SpeechUnauthorizedError):
        await run_tts_qualification_benchmark(
            engine=live_tts,
            text_prompts=["Hello"],
            voice_id="v1",
            api_key_present=True,
        )

    # Partial flag enablement still blocks LIVE execution
    with pytest.raises(QualificationGuardrailError) as partial_exc:
        await run_tts_qualification_benchmark(
            engine=live_tts,
            text_prompts=["Hello"],
            voice_id="v1",
            credential_mode="CENTRAL",
            central_sources={"cartesia": "sandbox-cartesia-token"},
            guardrail_config=SandboxGuardrailConfig(allow_live_execution=True),
            pricing_usd_per_request={"cartesia": 0.01},
            env_mapping={"REAL_PROVIDER_BENCHMARKS_ENABLED": "true"},
        )
    assert partial_exc.value.code == GuardrailErrorCode.LIVE_EXECUTION_DISABLED

    # default_websocket_connector directly refuses outbound connection unless BOTH env flags active
    with pytest.raises(SpeechUnauthorizedError):
        await default_websocket_connector("wss://api.cartesia.ai/tts/websocket", {"X-API-Key": "nope"}, 1.0)

    # Triple lock required
    with pytest.raises(QualificationGuardrailError) as triple_lock:
        assert_live_execution_authorized(
            SandboxGuardrailConfig(allow_live_execution=False),
            env_mapping={
                "REAL_PROVIDER_BENCHMARKS_ENABLED": "true",
                "NEXUS_PHASE3C4B_LIVE_AUTHORIZED": "true",
            },
        )
    assert triple_lock.value.code == GuardrailErrorCode.LIVE_EXECUTION_DISABLED


@pytest.mark.asyncio
async def test_20_zero_outbound_network_and_injected_runner_attribution(
    _block_all_outbound_network: Dict[str, int],
) -> None:
    injected_tts = _make_injected_cartesia()
    report = await run_tts_qualification_benchmark(
        engine=injected_tts,
        text_prompts=["prompt one", "prompt two"],
        voice_id="voice-sandbox-1",
        credential_mode="CENTRAL",
        central_sources={"cartesia": "sandbox-cartesia-token"},
        guardrail_config=SandboxGuardrailConfig(max_spend_usd=5.0, max_requests=10, max_prompts=10),
        pricing_usd_per_request={"cartesia": 0.02},
        env_mapping={},
    )
    assert report["transport_mode"] == "INJECTED"
    assert report["sample_count"] == 2
    assert report["error_count"] == 0
    assert report["credential_preflight"]["network_calls_attempted"] == 0
    assert report["by_transport_mode"]["INJECTED"]["total_records"] == 2
    assert "LIVE" not in report["by_transport_mode"]
    assert report["guardrail_summary"]["confirmed_provider_spend_usd"] == 0.0
    assert report["guardrail_summary"]["simulated_estimated_spend_usd"] == pytest.approx(0.04)
    assert _block_all_outbound_network["blocked_calls"] == 0

    ve_cfg = VoiceEngineConfig(allow_explicit_test_mock=True)
    reg = SpeechEngineRegistry(ve_cfg)
    reg.register_stt(_DummyMockSTT())
    reg.register_tts(_DummyMockTTS())
    runtime = NexusVoiceRuntime(
        config=ve_cfg,
        registry=reg,
        session_manager=VoiceSessionManager(
            config=ve_cfg,
            ownership_validator=lambda _sid, _gen: True,
        ),
    )
    sess = VoiceSessionContext(
        tenant_id="tenant-mock",
        agent_id="agent-mock",
        session_id="sess-mock-1",
        correlation_id="corr-mock-1",
        principal_id="user-1",
        fencing_generation=1,
        sample_rate=16000,
    )
    await runtime.start_session(sess, stt_engine_id="mock-stt")
    await runtime.push_audio(
        AudioInputFrame(
            tenant_id=sess.tenant_id,
            session_id=sess.session_id,
            correlation_id=sess.correlation_id,
            sequence=1,
            timestamp_ns=10_000_000,
            data=b"\x01\x00" * 320,
            sample_rate=16000,
        ),
        stt_engine_id="mock-stt",
    )

    async def _llm(ctx, txt, cancel):
        return "hi"

    frames, metrics = await runtime.run_turn(
        session=sess,
        stt_engine_id="mock-stt",
        tts_engine_id="mock-tts",
        tts_voice_id="v1",
        llm_callback=_llm,
    )
    assert len(frames) >= 1
    assert metrics.transport_mode == TransportMode.MOCK
    assert runtime.observability.summary()["by_transport_mode"]["MOCK"]["total_records"] == 1
    await runtime.end_session(
        tenant_id=sess.tenant_id,
        session_id=sess.session_id,
        stt_engine_id="mock-stt",
    )

    stage = StageTimingBreakdown(
        audio_frame_processing_ms=1.0,
        stt_delivery_ms=2.0,
        llm_ttft_ms=3.0,
        tts_first_chunk_ms=4.0,
        livekit_publish_ms=1.0,
        complete_turn_ms=10.0,
        queue_depth=0,
        memory_mb=100.0,
        is_mock=False,
        utterance_id="u1",
        transport_mode=TransportMode.INJECTED,
        stt_transport_mode=TransportMode.INJECTED,
        tts_transport_mode=TransportMode.INJECTED,
        llm_transport_mode=TransportMode.INJECTED,
    )
    assert stage.transport_mode == TransportMode.INJECTED
