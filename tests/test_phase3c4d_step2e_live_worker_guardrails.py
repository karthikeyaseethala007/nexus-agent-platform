"""
Phase 3C.4D Step 2E Offline Tests: OF-2D-01 Live Worker Guardrail Remediation.

Strictly offline:
- Zero external DNS, HTTP, WebSocket, or paid API calls ($0.00 spend).
- Real `websockets.connect`, sockets, and outbound `httpx` sends are blocked by an
  autouse network guard and counted explicitly.
- Rejected LIVE paths are verified to have `connect_calls == 0` BEFORE connector invocation.
"""

from __future__ import annotations

import asyncio
import base64
import json
import socket
import time
import uuid
from typing import Any, Dict, List, Mapping, Optional, Tuple

import httpx
import pytest
import websockets

from src.core.model_manager import (
    CredentialMode,
    ExecutionMode,
    MockProviderAdapter,
    ModelManager,
    ProviderType,
)
from src.core.pricing_catalogue import PricingCatalogue
from src.voice_engine.cartesia_adapter import CartesiaStreamingTTS
from src.voice_engine.contracts import (
    AudioEncoding,
    AudioInputFrame,
    CancellationContext,
    EngineOperation,
    LicenseStatus,
    SpeechEngineCapabilities,
    SpeechEngineHealth,
    SpeechGenerationRequest,
    TransportMode,
    VoiceEngineConfig,
    VoiceSessionContext,
)
from src.voice_engine.deepgram_adapter import DeepgramStreamingSTT
from src.voice_engine.elevenlabs_adapter import ElevenLabsStreamingTTS
from src.voice_engine.interfaces import (
    SpeechEngineRegistry,
    SpeechProviderFailureError,
    SpeechTimeoutError,
    SpeechUnauthorizedError,
    StreamingSTTEngine,
)
from src.voice_engine.livekit_worker_integration import (
    LiveKitVoiceEngineWorkerHost,
    WorkerSessionSpec,
)
from src.voice_engine.openrouter_accounting import (
    GuardedOpenRouterAdapter,
    GuardedOpenRouterRuntime,
    OpenRouterBudgetPolicy,
    OpenRouterSettlementLedger,
    SettlementStatus,
)
from src.voice_engine.provider_adapters import default_websocket_connector
from src.voice_engine.qualification_guardrails import (
    DEFAULT_SANDBOX_MAX_SPEND_USD,
    GuardrailErrorCode,
    LiveConnectionPermit,
    QualificationGuardrailError,
    ReservationOutcome,
    SandboxGuardrailConfig,
    SandboxGuardrailController,
    bind_live_connection_permit,
    issue_live_connection_permit,
    settle_live_permit,
    validate_and_consume_live_permit,
)


# ---------------------------------------------------------------------------
# Strict Zero-Network Autouse Guard (tracks any real network/dial attempts)
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _block_external_network(monkeypatch: pytest.MonkeyPatch) -> Dict[str, int]:
    attempts = {"blocked": 0, "ws_real_dials": 0, "http_real_sends": 0}
    real_async_send = httpx.AsyncClient.send

    def _deny(op: str):
        def _blocker(*args: Any, **kwargs: Any) -> Any:
            attempts["blocked"] += 1
            if op == "websockets.connect":
                attempts["ws_real_dials"] += 1
            if "httpx" in op:
                attempts["http_real_sends"] += 1
            raise AssertionError(f"Real network operation forbidden in Step 2E tests: {op}")

        return _blocker

    async def _guard_async_send(self_client: httpx.AsyncClient, request: httpx.Request, *args: Any, **kwargs: Any) -> Any:
        t = getattr(self_client, "_transport", None)
        t_name = type(t).__name__
        if "_InterceptingAsyncTransport" in t_name or "_ScriptedSSETransport" in t_name:
            inner = getattr(t, "_inner", t)
            if isinstance(t, _ScriptedSSETransport) or isinstance(inner, _ScriptedSSETransport):
                return await real_async_send(self_client, request, *args, **kwargs)
        attempts["blocked"] += 1
        attempts["http_real_sends"] += 1
        raise AssertionError("Real outbound HTTPX send forbidden in Step 2E tests")

    monkeypatch.setattr(socket, "getaddrinfo", _deny("socket.getaddrinfo"))
    monkeypatch.setattr(socket, "create_connection", _deny("socket.create_connection"))
    monkeypatch.setattr(socket.socket, "connect", _deny("socket.socket.connect"))
    monkeypatch.setattr(websockets, "connect", _deny("websockets.connect"))
    monkeypatch.setattr(httpx.Client, "send", _deny("httpx.Client.send"))
    monkeypatch.setattr(httpx.AsyncClient, "send", _guard_async_send)
    return attempts


# ---------------------------------------------------------------------------
# Counting Offline Fake Connectors & Helpers
# ---------------------------------------------------------------------------


def _pcm20ms(sample_rate: int = 24000, amp: int = 1000) -> bytes:
    samples = (sample_rate * 20) // 1000
    val = int(amp).to_bytes(2, "little", signed=True)
    return val * samples


class _CountingFakeWS:
    def __init__(
        self,
        *,
        scripted_on_send: Optional[Any] = None,
        inbound_queue: Optional[List[Optional[str]]] = None,
        fail_on_recv: Optional[Exception] = None,
    ) -> None:
        self._open = True
        self.sent_texts: List[str] = []
        self.sent_bytes: int = 0
        self.closed_calls = 0
        self._responses: asyncio.Queue[Optional[str]] = asyncio.Queue()
        self._scripted_on_send = scripted_on_send
        self._fail_on_recv = fail_on_recv
        for item in inbound_queue or []:
            self._responses.put_nowait(item)

    @property
    def is_open(self) -> bool:
        return self._open

    async def send_text(self, payload: str) -> None:
        self.sent_texts.append(payload)
        if self._scripted_on_send is not None:
            for item in self._scripted_on_send(payload):
                await self._responses.put(item)

    async def send_bytes(self, payload: bytes) -> None:
        self.sent_bytes += len(payload)

    async def recv(self) -> Optional[str]:
        if self._fail_on_recv is not None:
            if isinstance(self._fail_on_recv, asyncio.TimeoutError):
                await asyncio.sleep(2.0)
            raise self._fail_on_recv
        return await self._responses.get()

    async def close(self) -> None:
        self._open = False
        self.closed_calls += 1
        await self._responses.put(None)


class _CountingWSConnector:
    def __init__(self, ws_factory: Any = None, fail_exc: Optional[Exception] = None) -> None:
        self.calls: int = 0
        self.urls: List[str] = []
        self.headers: List[Dict[str, str]] = []
        self._factory = ws_factory
        self._fail_exc = fail_exc
        self.created_sockets: List[_CountingFakeWS] = []

    async def __call__(self, url: str, headers: Dict[str, str], timeout_sec: float) -> _CountingFakeWS:
        self.calls += 1
        self.urls.append(url)
        self.headers.append(dict(headers))
        if self._fail_exc is not None:
            raise self._fail_exc
        ws = self._factory() if self._factory is not None else _CountingFakeWS()
        self.created_sockets.append(ws)
        return ws


class _RecordingAudioSource:
    def __init__(self, *, slow_delay_sec: float = 0.0) -> None:
        self.frames: List[Any] = []
        self.cleared_count = 0
        self.slow_delay_sec = slow_delay_sec
        self.first_frame_evt = asyncio.Event()

    async def capture_frame(self, frame: Any) -> None:
        if self.slow_delay_sec > 0:
            await asyncio.sleep(self.slow_delay_sec)
        self.frames.append(frame)
        self.first_frame_evt.set()

    def clear_queue(self) -> None:
        self.cleared_count += 1


class _ScriptedSSETransport(httpx.AsyncBaseTransport):
    def __init__(self, builder: Any) -> None:
        self._builder = builder
        self.calls: int = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        req_id = request.headers.get("X-Request-Id") or f"sse-{self.calls}"
        body = {}
        try:
            if request.content:
                body = json.loads(request.content.decode("utf-8"))
        except Exception:
            body = {}
        if not body.get("stream", False):
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                json={
                    "id": req_id,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "Non-streaming hello."}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
                },
            )
        chunks = self._builder(req_id, request)

        class _Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                for delay, raw in chunks:
                    if delay > 0:
                        await asyncio.sleep(delay)
                    yield raw

        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Stream())


class _FakeDummyMockSTT(StreamingSTTEngine):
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

    async def health(self) -> SpeechEngineHealth:
        return SpeechEngineHealth(engine_id="mock-stt", healthy=True)

    async def open_stream(self, session: VoiceSessionContext, cancellation: CancellationContext) -> None:
        return

    async def push_frame(self, frame: AudioInputFrame, cancellation: CancellationContext) -> None:
        return

    async def stream_results(self, session: VoiceSessionContext, cancellation: CancellationContext):
        if False:
            yield  # pragma: no cover

    async def close_stream(self, session: VoiceSessionContext) -> None:
        return


def _make_openrouter_stack(
    *,
    max_spend_usd: float = DEFAULT_SANDBOX_MAX_SPEND_USD,
    max_request_cost_usd: Optional[float] = 1.0,
    allow_live: bool = False,
    max_requests: int = 100,
    max_sessions: int = 1,
    max_concurrent_sessions: int = 1,
    pricing: Optional[Mapping[str, float]] = None,
    sse_builder: Optional[Any] = None,
) -> Tuple[ModelManager, SandboxGuardrailController, GuardedOpenRouterRuntime, Optional[_ScriptedSSETransport]]:
    pc = PricingCatalogue()
    mm = ModelManager(
        execution_mode=ExecutionMode.LIVE_ONLY,
        pricing_catalogue=pc,
        central_openrouter_key_resolver=lambda: "sk-or-sbx-nonprod-never-logged-token",
    )
    for t in ("tenant-sbx-a", "tenant-sbx-b"):
        mm.set_tenant_credential_mode(t, CredentialMode.CENTRAL.value)
        mm.set_tenant_quota_usd(t, max_spend_usd)

    transport = None
    if sse_builder is not None:
        transport = _ScriptedSSETransport(sse_builder)
        mm.register_adapter(ProviderType.OPENROUTER, GuardedOpenRouterAdapter(http_transport=transport))
    else:
        mm.register_adapter(ProviderType.OPENROUTER, GuardedOpenRouterAdapter())

    ctrl = SandboxGuardrailController(
        config=SandboxGuardrailConfig(
            max_spend_usd=max_spend_usd,
            max_requests=max_requests,
            max_prompts=50,
            max_sessions=max_sessions,
            max_concurrent_sessions=max_concurrent_sessions,
            max_duration_sec=300.0,
            max_request_cost_usd=max_request_cost_usd,
            allow_live_execution=allow_live,
        ),
        pricing_usd_per_request=pricing,
    )
    runtime = GuardedOpenRouterRuntime(
        model_manager=mm,
        guardrail_controller=ctrl,
        ledger=OpenRouterSettlementLedger(),
        policy=OpenRouterBudgetPolicy(max_request_cost_usd=max_request_cost_usd),
    )
    return mm, ctrl, runtime, transport


def _make_worker_host(
    *,
    stt: Any,
    tts: Any,
    allow_mock: bool = False,
) -> LiveKitVoiceEngineWorkerHost:
    cfg = VoiceEngineConfig(
        environment="test",
        commercial_mode=not allow_mock,
        allow_explicit_test_mock=allow_mock,
    )
    reg = SpeechEngineRegistry(cfg)
    reg.register_stt(stt)
    reg.register_tts(tts)
    return LiveKitVoiceEngineWorkerHost(config=cfg, registry=reg)


def _cartesia_ws_factory() -> _CountingWSConnector:
    pcm_b64 = base64.b64encode(_pcm20ms(24000, 1200)).decode()

    def _on_send(msg: str) -> List[str]:
        obj = json.loads(msg)
        cid = obj["context_id"]
        if obj.get("cancel"):
            return [json.dumps({"context_id": cid, "done": True})]
        if obj.get("continue") is False:
            return [json.dumps({"context_id": cid, "done": True})]
        return [json.dumps({"context_id": cid, "data": pcm_b64, "done": False})]

    return _CountingWSConnector(lambda: _CountingFakeWS(scripted_on_send=_on_send))


def _worker_spec(
    *,
    tenant_id: str = "tenant-sbx-a",
    session_id: Optional[str] = None,
    tts_price: Optional[float] = 0.02,
    env_mapping: Optional[Mapping[str, str]] = None,
    require_live_only: bool = False,
    enable_streaming_llm: bool = True,
    llm_mode_override: Optional[TransportMode] = None,
) -> WorkerSessionSpec:
    sid = session_id or f"sess-{uuid.uuid4().hex[:8]}"
    return WorkerSessionSpec(
        tenant_id=tenant_id,
        agent_id="agent-sbx-1",
        session_id=sid,
        correlation_id=f"corr-{sid}",
        principal_id="operator-sbx",
        stt_engine_id="deepgram-nova3",
        tts_engine_id="cartesia-sonic3",
        tts_voice_id="voice-1",
        model_id="openai/gpt-4o-mini",
        credential_mode="CENTRAL",
        enable_streaming_llm=enable_streaming_llm,
        tts_pricing_usd_per_request=tts_price,
        env_mapping=env_mapping,
        require_live_only=require_live_only,
        llm_transport_mode_override=llm_mode_override,
    )


def _make_ctx(
    tenant_id: str = "tenant-sbx-a",
    session_id: str = "s1",
    correlation_id: str = "c1",
    principal_id: str = "u1",
) -> VoiceSessionContext:
    return VoiceSessionContext(
        tenant_id=tenant_id,
        agent_id="a1",
        session_id=session_id,
        correlation_id=correlation_id,
        principal_id=principal_id,
        fencing_generation=1,
    )


# ---------------------------------------------------------------------------
# 1-8: Authorization and Reservation Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_01_allow_live_execution_false_prevents_stt_connection(
    monkeypatch: pytest.MonkeyPatch,
    _block_external_network: Dict[str, int],
) -> None:
    monkeypatch.setenv("REAL_PROVIDER_BENCHMARKS_ENABLED", "true")
    monkeypatch.setenv("NEXUS_PHASE3C4B_LIVE_AUTHORIZED", "true")

    stt = DeepgramStreamingSTT(api_key="sbx-dg-key")
    tts = CartesiaStreamingTTS(api_key="sbx-ca-key")
    host = _make_worker_host(stt=stt, tts=tts)
    mm, ctrl, runtime, _ = _make_openrouter_stack(allow_live=False, max_request_cost_usd=1.0)

    spec = _worker_spec(
        env_mapping={"REAL_PROVIDER_BENCHMARKS_ENABLED": "true", "NEXUS_PHASE3C4B_LIVE_AUTHORIZED": "true"}
    )
    with pytest.raises(QualificationGuardrailError) as exc:
        await host.start_session(
            spec=spec,
            audio_source=_RecordingAudioSource(),
            model_manager=mm,
            guarded_runtime=runtime,
            guardrail_controller=ctrl,
            ownership_validator=lambda _s, g: g == 1,
        )
    assert exc.value.code == GuardrailErrorCode.LIVE_EXECUTION_DISABLED
    assert _block_external_network["ws_real_dials"] == 0


@pytest.mark.asyncio
async def test_02_missing_env_flags_prevent_stt_connection(
    _block_external_network: Dict[str, int],
) -> None:
    stt = DeepgramStreamingSTT(api_key="sbx-dg-key")
    tts = CartesiaStreamingTTS(api_key="sbx-ca-key")
    host = _make_worker_host(stt=stt, tts=tts)
    mm, ctrl, runtime, _ = _make_openrouter_stack(allow_live=True, max_request_cost_usd=1.0)

    spec = _worker_spec(env_mapping={"REAL_PROVIDER_BENCHMARKS_ENABLED": "true"})  # missing 2nd env lock
    with pytest.raises(QualificationGuardrailError) as exc:
        await host.start_session(
            spec=spec,
            audio_source=_RecordingAudioSource(),
            model_manager=mm,
            guarded_runtime=runtime,
            guardrail_controller=ctrl,
            ownership_validator=lambda _s, g: g == 1,
        )
    assert exc.value.code == GuardrailErrorCode.LIVE_EXECUTION_DISABLED
    assert _block_external_network["ws_real_dials"] == 0


@pytest.mark.asyncio
async def test_03_missing_env_flags_prevent_tts_connection(
    monkeypatch: pytest.MonkeyPatch,
    _block_external_network: Dict[str, int],
) -> None:
    monkeypatch.delenv("REAL_PROVIDER_BENCHMARKS_ENABLED", raising=False)
    monkeypatch.delenv("NEXUS_PHASE3C4B_LIVE_AUTHORIZED", raising=False)

    stt_conn = _CountingWSConnector()
    stt = DeepgramStreamingSTT(api_key="sbx-dg-key", ws_connector=stt_conn)
    live_tts = CartesiaStreamingTTS(api_key="sbx-ca-key")
    host = _make_worker_host(stt=stt, tts=live_tts)

    mm, ctrl, runtime, _ = _make_openrouter_stack(
        allow_live=True,
        max_request_cost_usd=1.0,
        pricing={"deepgram": 0.038501, "cartesia": 0.02},
    )
    sess = await host.start_session(
        spec=_worker_spec(env_mapping={}, llm_mode_override=TransportMode.MOCK),
        audio_source=_RecordingAudioSource(),
        model_manager=mm,
        guarded_runtime=runtime,
        guardrail_controller=ctrl,
        ownership_validator=lambda _s, g: g == 1,
    )
    try:
        with pytest.raises(QualificationGuardrailError) as exc:
            sess._issue_tts_turn_permit("tts_incremental_session")
        assert exc.value.code == GuardrailErrorCode.LIVE_EXECUTION_DISABLED
        assert _block_external_network["ws_real_dials"] == 0
    finally:
        await sess.shutdown()


@pytest.mark.asyncio
async def test_04_failed_stt_reservation_prevents_connector_invocation(
    _block_external_network: Dict[str, int],
) -> None:
    stt_conn = _CountingWSConnector()
    tts_conn = _cartesia_ws_factory()
    stt = DeepgramStreamingSTT(api_key="sbx-dg-key", ws_connector=stt_conn, require_guardrail=True)
    tts = CartesiaStreamingTTS(api_key="sbx-ca-key", ws_connector=tts_conn, require_guardrail=True)
    host = _make_worker_host(stt=stt, tts=tts)

    # Budget too small ($0.01 < $0.038501 Deepgram 300s bound)
    mm, ctrl, runtime, _ = _make_openrouter_stack(
        max_spend_usd=0.01,
        max_request_cost_usd=0.01,
        allow_live=False,
    )
    with pytest.raises(QualificationGuardrailError) as exc:
        await host.start_session(
            spec=_worker_spec(),
            audio_source=_RecordingAudioSource(),
            model_manager=mm,
            guarded_runtime=runtime,
            guardrail_controller=ctrl,
            ownership_validator=lambda _s, g: g == 1,
        )
    assert exc.value.code == GuardrailErrorCode.BUDGET_CAP_EXCEEDED
    assert stt_conn.calls == 0
    assert ctrl.snapshot()["active_sessions"] == 0


@pytest.mark.asyncio
async def test_05_failed_tts_reservation_prevents_connector_invocation(
    _block_external_network: Dict[str, int],
) -> None:
    stt_conn = _CountingWSConnector()
    tts_conn = _cartesia_ws_factory()
    stt = DeepgramStreamingSTT(api_key="sbx-dg-key", ws_connector=stt_conn)
    tts = CartesiaStreamingTTS(api_key="sbx-ca-key", ws_connector=tts_conn, require_guardrail=True)
    host = _make_worker_host(stt=stt, tts=tts)

    mm, ctrl, runtime, _ = _make_openrouter_stack(
        max_spend_usd=0.01,
        max_request_cost_usd=0.01,
        allow_live=False,
    )
    sess = await host.start_session(
        spec=_worker_spec(tts_price=0.05),  # > 0.01 cap
        audio_source=_RecordingAudioSource(),
        model_manager=mm,
        guarded_runtime=runtime,
        guardrail_controller=ctrl,
        ownership_validator=lambda _s, g: g == 1,
    )
    try:
        with pytest.raises(QualificationGuardrailError) as exc:
            sess._issue_tts_turn_permit("tts_incremental_session")
        assert exc.value.code == GuardrailErrorCode.BUDGET_CAP_EXCEEDED
        assert tts_conn.calls == 0
    finally:
        await sess.shutdown()


@pytest.mark.asyncio
async def test_06_missing_max_request_cost_usd_fails_closed_before_connection(
    _block_external_network: Dict[str, int],
) -> None:
    stt = DeepgramStreamingSTT(api_key="sbx-dg-key")
    tts = CartesiaStreamingTTS(api_key="sbx-ca-key")
    host = _make_worker_host(stt=stt, tts=tts)
    mm, ctrl, runtime, _ = _make_openrouter_stack(allow_live=True, max_request_cost_usd=None)

    env = {"REAL_PROVIDER_BENCHMARKS_ENABLED": "true", "NEXUS_PHASE3C4B_LIVE_AUTHORIZED": "true"}
    with pytest.raises(QualificationGuardrailError) as exc:
        await host.start_session(
            spec=_worker_spec(env_mapping=env),
            audio_source=_RecordingAudioSource(),
            model_manager=mm,
            guarded_runtime=runtime,
            guardrail_controller=ctrl,
            ownership_validator=lambda _s, g: g == 1,
        )
    assert exc.value.code == GuardrailErrorCode.INVALID_BUDGET_CONFIG
    assert _block_external_network["ws_real_dials"] == 0


@pytest.mark.asyncio
async def test_07_unknown_tts_pricing_fails_closed_before_connection(
    _block_external_network: Dict[str, int],
) -> None:
    stt_conn = _CountingWSConnector()
    tts_conn = _cartesia_ws_factory()
    stt = DeepgramStreamingSTT(api_key="sbx-dg-key", ws_connector=stt_conn)
    tts = CartesiaStreamingTTS(api_key="sbx-ca-key", ws_connector=tts_conn, require_guardrail=True)
    host = _make_worker_host(stt=stt, tts=tts)
    mm, ctrl, runtime, _ = _make_openrouter_stack(allow_live=False, max_request_cost_usd=1.0)

    sess = await host.start_session(
        spec=_worker_spec(tts_price=None),
        audio_source=_RecordingAudioSource(),
        model_manager=mm,
        guarded_runtime=runtime,
        guardrail_controller=ctrl,
        ownership_validator=lambda _s, g: g == 1,
    )
    try:
        with pytest.raises(QualificationGuardrailError) as exc:
            sess._issue_tts_turn_permit("tts_incremental_session")
        assert exc.value.code == GuardrailErrorCode.UNKNOWN_PROVIDER_PRICE
        assert tts_conn.calls == 0
    finally:
        await sess.shutdown()


@pytest.mark.asyncio
async def test_08_invalid_expired_settled_and_forged_permit_cannot_be_reused(
    _block_external_network: Dict[str, int],
) -> None:
    _, ctrl, _, _ = _make_openrouter_stack(
        allow_live=False,
        max_request_cost_usd=1.0,
        pricing={"cartesia": 0.02},
    )

    # 1) Forged permit rejected at connector boundary
    forged = LiveConnectionPermit(
        permit_id="perm-forged",
        reservation_id="res-forged",
        controller=ctrl,
        tenant_id="tenant-sbx-a",
        session_id="s1",
        provider="cartesia",
        operation="tts_stream",
        transport_mode=TransportMode.INJECTED,
        estimated_cost_usd=0.02,
        currency="USD",
        expires_at_monotonic=time.monotonic() + 60.0,
        _mint_secret="fake-secret",
    )
    with pytest.raises(QualificationGuardrailError) as exc_forged:
        validate_and_consume_live_permit(
            forged,
            expected_provider="cartesia",
            expected_tenant_id="tenant-sbx-a",
            require_live_locks=False,
        )
    assert exc_forged.value.code == GuardrailErrorCode.LIVE_EXECUTION_DISABLED

    # 2) Expired permit rejected
    exp_permit = issue_live_connection_permit(
        ctrl,
        provider="cartesia",
        operation="tts_stream",
        tenant_id="tenant-sbx-a",
        session_id="s1",
        transport_mode=TransportMode.INJECTED,
        ttl_sec=0.01,
    )
    await asyncio.sleep(0.025)
    with pytest.raises(QualificationGuardrailError) as exc_exp:
        validate_and_consume_live_permit(
            exp_permit,
            expected_provider="cartesia",
            expected_tenant_id="tenant-sbx-a",
            require_live_locks=False,
        )
    assert exc_exp.value.code == GuardrailErrorCode.DURATION_CAP_EXCEEDED
    settle_live_permit(exp_permit, outcome=ReservationOutcome.FAILED_BEFORE_DISPATCH)

    # 3) Settled permit cannot be reused
    with pytest.raises(QualificationGuardrailError) as exc_set:
        validate_and_consume_live_permit(
            exp_permit,
            expected_provider="cartesia",
            expected_tenant_id="tenant-sbx-a",
            require_live_locks=False,
        )
    assert exc_set.value.code == GuardrailErrorCode.INVALID_BUDGET_CONFIG


# ---------------------------------------------------------------------------
# 9-14: Bypass Resistance Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_09_direct_live_stt_adapter_invocation_cannot_bypass_guard(
    monkeypatch: pytest.MonkeyPatch,
    _block_external_network: Dict[str, int],
) -> None:
    monkeypatch.setenv("REAL_PROVIDER_BENCHMARKS_ENABLED", "true")
    monkeypatch.setenv("NEXUS_PHASE3C4B_LIVE_AUTHORIZED", "true")

    ctx = _make_ctx(session_id="s-direct-dg", correlation_id="c-direct-dg")
    cancel = CancellationContext(correlation_id="c-direct-dg")

    # Even with both env flags set, direct LIVE STT fails before websockets.connect
    stt_live = DeepgramStreamingSTT(api_key="sbx-dg-key")
    with pytest.raises(QualificationGuardrailError):
        await stt_live.open_stream(ctx, cancel)
    assert _block_external_network["ws_real_dials"] == 0

    # Counting guarded STT adapter also stops before connector invocation
    stt_conn = _CountingWSConnector()
    stt_guarded = DeepgramStreamingSTT(api_key="sbx-dg-key", ws_connector=stt_conn, require_guardrail=True)
    with pytest.raises(QualificationGuardrailError):
        await stt_guarded.open_stream(ctx, cancel)
    assert stt_conn.calls == 0


@pytest.mark.asyncio
async def test_10_direct_live_tts_and_llm_adapter_cannot_bypass_guard(
    monkeypatch: pytest.MonkeyPatch,
    _block_external_network: Dict[str, int],
) -> None:
    monkeypatch.setenv("REAL_PROVIDER_BENCHMARKS_ENABLED", "true")
    monkeypatch.setenv("NEXUS_PHASE3C4B_LIVE_AUTHORIZED", "true")

    ctx = _make_ctx(session_id="s-direct-tts", correlation_id="c-direct-tts")
    req = SpeechGenerationRequest(
        tenant_id="tenant-sbx-a",
        agent_id="a1",
        session_id="s-direct-tts",
        correlation_id="c-direct-tts",
        utterance_id="utt-1",
        text="Test bypass",
        engine_id="cartesia-sonic3",
        voice_id="v1",
        target_sample_rate=24000,
    )
    cancel = CancellationContext(correlation_id="c-direct-tts")

    for cls in (CartesiaStreamingTTS, ElevenLabsStreamingTTS):
        live_engine = cls(api_key="sbx-tts-key")
        with pytest.raises(QualificationGuardrailError):
            async for _ in live_engine.synthesize_stream(req, ctx, cancel):
                pass
        with pytest.raises(QualificationGuardrailError):
            await live_engine.open_incremental_session(req, ctx, cancel)

        cnt_conn = _CountingWSConnector()
        guarded_engine = cls(api_key="sbx-tts-key", ws_connector=cnt_conn, require_guardrail=True)
        with pytest.raises(QualificationGuardrailError):
            await guarded_engine.open_incremental_session(req, ctx, cancel)
        assert cnt_conn.calls == 0

    # Direct LIVE GuardedOpenRouterAdapter outside GuardedOpenRouterRuntime cannot bypass
    mm, _, _, _ = _make_openrouter_stack()
    live_or = GuardedOpenRouterAdapter()
    from src.core.model_manager import ChatRequest

    chat_req = ChatRequest(
        messages=[{"role": "user", "content": "hi"}],
        model_id="openai/gpt-4o-mini",
        tenant_id="tenant-sbx-a",
        agent_id="a1",
        credential_mode="CENTRAL",
        max_tokens=32,
    )
    meta = mm.catalog["openai/gpt-4o-mini"]
    with pytest.raises(QualificationGuardrailError):
        await live_or.execute_chat(chat_req, meta, "sk-or-sbx")
    with pytest.raises(QualificationGuardrailError):
        async for _ in live_or.execute_stream(chat_req, meta, "sk-or-sbx"):
            pass

    assert _block_external_network["ws_real_dials"] == 0
    assert _block_external_network["http_real_sends"] == 0


@pytest.mark.asyncio
async def test_11_direct_connector_invocation_cannot_bypass_guard(
    monkeypatch: pytest.MonkeyPatch,
    _block_external_network: Dict[str, int],
) -> None:
    monkeypatch.setenv("REAL_PROVIDER_BENCHMARKS_ENABLED", "true")
    monkeypatch.setenv("NEXUS_PHASE3C4B_LIVE_AUTHORIZED", "true")

    for url in (
        "wss://api.deepgram.com/v1/listen",
        "wss://api.cartesia.ai/tts/websocket",
        "wss://api.elevenlabs.io/v1/text-to-speech/v1/stream-input",
    ):
        with pytest.raises(SpeechUnauthorizedError):
            await default_websocket_connector(url, {"Authorization": "Token sbx"}, 1.0)
    assert _block_external_network["ws_real_dials"] == 0


@pytest.mark.asyncio
async def test_12_reconnect_attempts_require_valid_auth_and_fresh_reservation(
    _block_external_network: Dict[str, int],
) -> None:
    conn = _CountingWSConnector()
    stt = DeepgramStreamingSTT(api_key="sbx-dg-key", ws_connector=conn, require_guardrail=True)
    _, ctrl, _, _ = _make_openrouter_stack(
        allow_live=False,
        max_request_cost_usd=1.0,
        pricing={"deepgram": 0.038501},
    )
    ctx = _make_ctx(session_id="s-recon", correlation_id="c-recon")
    cancel = CancellationContext(correlation_id="c-recon")

    p1 = issue_live_connection_permit(
        ctrl,
        provider="deepgram",
        operation="stt_session",
        tenant_id="tenant-sbx-a",
        session_id="s-recon",
        transport_mode=TransportMode.INJECTED,
    )
    with bind_live_connection_permit(p1):
        await stt.open_stream(ctx, cancel)
    assert conn.calls == 1
    await stt.close_stream(ctx)
    settle_live_permit(p1, outcome=ReservationOutcome.CONFIRMED, confirmed_cost_usd=0.002)

    # Reconnect reusing p1 MUST be rejected with 0 calls
    with bind_live_connection_permit(p1):
        with pytest.raises(QualificationGuardrailError):
            await stt.open_stream(ctx, cancel)
    assert conn.calls == 1

    # Fresh permit allows clean reconnect
    p2 = issue_live_connection_permit(
        ctrl,
        provider="deepgram",
        operation="stt_session",
        tenant_id="tenant-sbx-a",
        session_id="s-recon",
        transport_mode=TransportMode.INJECTED,
    )
    with bind_live_connection_permit(p2):
        await stt.open_stream(ctx, cancel)
    assert conn.calls == 2
    await stt.close_stream(ctx)
    settle_live_permit(p2, outcome=ReservationOutcome.CONFIRMED, confirmed_cost_usd=0.002)


@pytest.mark.asyncio
async def test_13_retry_attempts_cannot_reuse_already_consumed_reservation(
    _block_external_network: Dict[str, int],
) -> None:
    conn = _CountingWSConnector(fail_exc=RuntimeError("transient tcp reset"))
    tts = ElevenLabsStreamingTTS(api_key="sbx-el-key", ws_connector=conn, require_guardrail=True)
    _, ctrl, _, _ = _make_openrouter_stack(
        allow_live=False,
        max_request_cost_usd=1.0,
        pricing={"elevenlabs": 0.02},
    )
    ctx = _make_ctx(session_id="s-retry", correlation_id="c-retry")
    req = SpeechGenerationRequest(
        tenant_id="tenant-sbx-a",
        agent_id="a1",
        session_id="s-retry",
        correlation_id="c-retry",
        utterance_id="utt-retry",
        text="Retry me",
        engine_id="elevenlabs-turbo-v2_5",
        voice_id="v1",
        target_sample_rate=24000,
    )
    cancel = CancellationContext(correlation_id="c-retry")
    permit = issue_live_connection_permit(
        ctrl,
        provider="elevenlabs",
        operation="tts_incremental_session",
        tenant_id="tenant-sbx-a",
        session_id="s-retry",
        transport_mode=TransportMode.INJECTED,
    )
    with bind_live_connection_permit(permit):
        with pytest.raises(SpeechProviderFailureError):
            await tts.open_incremental_session(req, ctx, cancel)
    assert conn.calls == 1
    assert permit.dispatched is True

    # Retry using same consumed permit MUST fail before connector invocation
    with bind_live_connection_permit(permit):
        with pytest.raises(QualificationGuardrailError):
            await tts.open_incremental_session(req, ctx, cancel)
    assert conn.calls == 1
    settle_live_permit(permit, outcome=ReservationOutcome.AMBIGUOUS)


@pytest.mark.asyncio
async def test_14_cross_tenant_and_cross_operation_permit_reuse_rejected(
    _block_external_network: Dict[str, int],
) -> None:
    conn = _CountingWSConnector()
    ca = CartesiaStreamingTTS(api_key="sbx-ca-key", ws_connector=conn, require_guardrail=True)
    _, ctrl, _, _ = _make_openrouter_stack(
        allow_live=False,
        max_request_cost_usd=1.0,
        pricing={"cartesia": 0.02},
    )
    permit_a = issue_live_connection_permit(
        ctrl,
        provider="cartesia",
        operation="tts_incremental_session",
        tenant_id="tenant-sbx-a",
        session_id="s-x",
        transport_mode=TransportMode.INJECTED,
    )

    # Cross-tenant attempt (tenant-sbx-b using tenant-sbx-a's permit)
    ctx_b = _make_ctx(tenant_id="tenant-sbx-b", session_id="s-x", correlation_id="c-x", principal_id="u2")
    req_b = SpeechGenerationRequest(
        tenant_id="tenant-sbx-b",
        agent_id="a1",
        session_id="s-x",
        correlation_id="c-x",
        utterance_id="utt-x",
        text="Cross tenant",
        engine_id="cartesia-sonic3",
        voice_id="v1",
        target_sample_rate=24000,
    )
    with bind_live_connection_permit(permit_a):
        with pytest.raises(QualificationGuardrailError) as exc_t:
            await ca.open_incremental_session(req_b, ctx_b, CancellationContext(correlation_id="c-x"))
    assert exc_t.value.code == GuardrailErrorCode.MISSING_TENANT_ID
    assert conn.calls == 0

    # Cross-operation attempt (same tenant-sbx-a, but calling synthesize_stream "tts_stream" instead of "tts_incremental_session")
    ctx_a = ctx_b.model_copy(update={"tenant_id": "tenant-sbx-a"})
    req_a = req_b.model_copy(update={"tenant_id": "tenant-sbx-a"})
    with bind_live_connection_permit(permit_a):
        with pytest.raises(QualificationGuardrailError) as exc_op:
            async for _ in ca.synthesize_stream(req_a, ctx_a, CancellationContext(correlation_id="c-x")):
                pass
    assert exc_op.value.code == GuardrailErrorCode.INVALID_BUDGET_CONFIG
    assert conn.calls == 0
    settle_live_permit(permit_a, outcome=ReservationOutcome.FAILED_BEFORE_DISPATCH)


# ---------------------------------------------------------------------------
# 15-20: Accounting and Cancellation Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_15_failed_before_dispatch_releases_reservation_cleanly(
    _block_external_network: Dict[str, int],
) -> None:
    _, ctrl, _, _ = _make_openrouter_stack(
        allow_live=False,
        max_spend_usd=5.0,
        max_request_cost_usd=1.0,
        pricing={"deepgram": 0.038501},
    )
    permit = issue_live_connection_permit(
        ctrl,
        provider="deepgram",
        operation="stt_session",
        tenant_id="tenant-sbx-a",
        session_id="s-pre",
        transport_mode=TransportMode.INJECTED,
    )
    assert ctrl.snapshot()["estimated_reserved_usd"] == pytest.approx(0.038501)

    res = settle_live_permit(permit, outcome=ReservationOutcome.FAILED_BEFORE_DISPATCH)
    assert res is not None and res.status == ReservationOutcome.FAILED_BEFORE_DISPATCH.value
    snap = ctrl.snapshot()
    assert snap["estimated_reserved_usd"] == 0.0
    assert snap["retained_ambiguous_usd"] == 0.0
    assert snap["confirmed_provider_spend_usd"] == 0.0
    assert snap["remaining_budget_usd"] == pytest.approx(5.0)


@pytest.mark.asyncio
async def test_16_ambiguous_dispatch_retains_reservation_even_on_release_attempt(
    _block_external_network: Dict[str, int],
) -> None:
    conn = _CountingWSConnector(fail_exc=ConnectionResetError("EOF during handshake"))
    ca = CartesiaStreamingTTS(api_key="sbx-ca-key", ws_connector=conn, require_guardrail=True)
    _, ctrl, _, _ = _make_openrouter_stack(
        allow_live=False,
        max_spend_usd=5.0,
        max_request_cost_usd=1.0,
        pricing={"cartesia": 0.04},
    )
    permit = issue_live_connection_permit(
        ctrl,
        provider="cartesia",
        operation="tts_incremental_session",
        tenant_id="tenant-sbx-a",
        session_id="s-amb",
        transport_mode=TransportMode.INJECTED,
    )
    ctx = _make_ctx(session_id="s-amb", correlation_id="c-amb")
    req = SpeechGenerationRequest(
        tenant_id="tenant-sbx-a",
        agent_id="a1",
        session_id="s-amb",
        correlation_id="c-amb",
        utterance_id="utt-amb",
        text="hello",
        engine_id="cartesia-sonic3",
        voice_id="v1",
        target_sample_rate=24000,
    )
    with bind_live_connection_permit(permit):
        with pytest.raises(SpeechProviderFailureError):
            await ca.open_incremental_session(req, ctx, CancellationContext(correlation_id="c-amb"))
    assert permit.dispatched is True

    # Even if someone mistakenly passes FAILED_BEFORE_DISPATCH, dispatched=True forces AMBIGUOUS retention
    res = settle_live_permit(permit, outcome=ReservationOutcome.FAILED_BEFORE_DISPATCH)
    assert res is not None and res.status == ReservationOutcome.AMBIGUOUS.value
    assert ctrl.snapshot()["retained_ambiguous_usd"] == pytest.approx(0.04)


@pytest.mark.asyncio
async def test_17_timeout_retains_reservation(
    _block_external_network: Dict[str, int],
) -> None:
    conn = _CountingWSConnector(lambda: _CountingFakeWS(fail_on_recv=asyncio.TimeoutError("slow upstream")))
    ca = CartesiaStreamingTTS(api_key="sbx-ca-key", ws_connector=conn, require_guardrail=True)
    _, ctrl, _, _ = _make_openrouter_stack(
        allow_live=False,
        max_spend_usd=5.0,
        max_request_cost_usd=1.0,
        pricing={"cartesia": 0.03},
    )
    permit = issue_live_connection_permit(
        ctrl,
        provider="cartesia",
        operation="tts_stream",
        tenant_id="tenant-sbx-a",
        session_id="s-to",
        transport_mode=TransportMode.INJECTED,
    )
    ctx = _make_ctx(session_id="s-to", correlation_id="c-to")
    req = SpeechGenerationRequest(
        tenant_id="tenant-sbx-a",
        agent_id="a1",
        session_id="s-to",
        correlation_id="c-to",
        utterance_id="utt-to",
        text="hello",
        engine_id="cartesia-sonic3",
        voice_id="v1",
        target_sample_rate=24000,
        timeout_ms=100,
    )
    with bind_live_connection_permit(permit):
        with pytest.raises(SpeechTimeoutError):
            async for _ in ca.synthesize_stream(req, ctx, CancellationContext(correlation_id="c-to")):
                pass
    settle_live_permit(permit, outcome=ReservationOutcome.TIMEOUT)
    assert ctrl.snapshot()["retained_ambiguous_usd"] == pytest.approx(0.03)


@pytest.mark.asyncio
async def test_18_cancellation_releases_pre_dispatch_and_retains_post_dispatch(
    _block_external_network: Dict[str, int],
) -> None:
    _, ctrl, _, _ = _make_openrouter_stack(
        allow_live=False,
        max_spend_usd=5.0,
        max_request_cost_usd=1.0,
        pricing={"cartesia": 0.05},
    )

    # Pre-dispatch cancellation -> released
    p_pre = issue_live_connection_permit(
        ctrl,
        provider="cartesia",
        operation="tts_stream",
        tenant_id="tenant-sbx-a",
        session_id="s-c1",
        transport_mode=TransportMode.INJECTED,
    )
    r_pre = settle_live_permit(p_pre, outcome=ReservationOutcome.CANCELLED)
    assert r_pre is not None and r_pre.status == ReservationOutcome.FAILED_BEFORE_DISPATCH.value
    assert ctrl.snapshot()["retained_ambiguous_usd"] == 0.0

    # Post-dispatch cancellation -> retained
    conn = _CountingWSConnector()
    ca = CartesiaStreamingTTS(api_key="sbx-ca-key", ws_connector=conn, require_guardrail=True)
    p_post = issue_live_connection_permit(
        ctrl,
        provider="cartesia",
        operation="tts_incremental_session",
        tenant_id="tenant-sbx-a",
        session_id="s-c2",
        transport_mode=TransportMode.INJECTED,
    )
    ctx = _make_ctx(session_id="s-c2", correlation_id="c-c2")
    req = SpeechGenerationRequest(
        tenant_id="tenant-sbx-a",
        agent_id="a1",
        session_id="s-c2",
        correlation_id="c-c2",
        utterance_id="utt-c2",
        text="hello",
        engine_id="cartesia-sonic3",
        voice_id="v1",
        target_sample_rate=24000,
    )
    with bind_live_connection_permit(p_post):
        sess = await ca.open_incremental_session(req, ctx, CancellationContext(correlation_id="c-c2"))
    await sess.cancel("user_barge_in")
    await sess.close()
    r_post = settle_live_permit(p_post, outcome=ReservationOutcome.CANCELLED)
    assert r_post is not None and r_post.status == ReservationOutcome.CANCELLED.value
    assert ctrl.snapshot()["retained_ambiguous_usd"] == pytest.approx(0.05)


@pytest.mark.asyncio
async def test_19_duplicate_settlement_is_idempotent(
    _block_external_network: Dict[str, int],
) -> None:
    _, ctrl, _, _ = _make_openrouter_stack(
        allow_live=False,
        max_spend_usd=5.0,
        max_request_cost_usd=1.0,
        pricing={"cartesia": 0.04},
    )
    p = issue_live_connection_permit(
        ctrl,
        provider="cartesia",
        operation="tts_stream",
        tenant_id="tenant-sbx-a",
        session_id="s-idem",
        transport_mode=TransportMode.INJECTED,
    )
    r1 = settle_live_permit(p, outcome=ReservationOutcome.CONFIRMED, confirmed_cost_usd=0.015)
    r2 = settle_live_permit(p, outcome=ReservationOutcome.CONFIRMED, confirmed_cost_usd=0.015)
    r3 = settle_live_permit(p, outcome=ReservationOutcome.AMBIGUOUS)
    assert r1 is r2 is r3
    snap = ctrl.snapshot()
    assert snap["confirmed_provider_spend_usd"] == pytest.approx(0.015)
    assert snap["retained_ambiguous_usd"] == 0.0


@pytest.mark.asyncio
async def test_20_reservation_and_settlement_cannot_exceed_usd50_cap(
    _block_external_network: Dict[str, int],
) -> None:
    conn = _CountingWSConnector()
    ca = CartesiaStreamingTTS(api_key="sbx-ca-key", ws_connector=conn, require_guardrail=True)
    _, ctrl, _, _ = _make_openrouter_stack(
        allow_live=False,
        max_spend_usd=DEFAULT_SANDBOX_MAX_SPEND_USD,
        max_request_cost_usd=30.0,
        pricing={"cartesia": 25.0},
    )
    p1 = issue_live_connection_permit(
        ctrl,
        provider="cartesia",
        operation="tts_stream",
        tenant_id="tenant-sbx-a",
        session_id="s-cap1",
        transport_mode=TransportMode.INJECTED,
        explicit_estimated_cost_usd=30.0,
    )
    settle_live_permit(p1, outcome=ReservationOutcome.CONFIRMED, confirmed_cost_usd=30.0)

    # Second $25 reservation (30 + 25 = 55 > 50) rejected pre-dispatch
    with pytest.raises(QualificationGuardrailError) as exc:
        issue_live_connection_permit(
            ctrl,
            provider="cartesia",
            operation="tts_stream",
            tenant_id="tenant-sbx-a",
            session_id="s-cap2",
            transport_mode=TransportMode.INJECTED,
            explicit_estimated_cost_usd=25.0,
        )
    assert exc.value.code == GuardrailErrorCode.BUDGET_CAP_EXCEEDED
    assert conn.calls == 0
    assert ctrl.snapshot()["confirmed_provider_spend_usd"] <= DEFAULT_SANDBOX_MAX_SPEND_USD


# ---------------------------------------------------------------------------
# 21-27: Lifecycle, Barge-In, Offline Compat & Audit Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_21_partial_stt_startup_failure_cleans_up_acquired_resources(
    _block_external_network: Dict[str, int],
) -> None:
    stt_conn = _CountingWSConnector(fail_exc=RuntimeError("ws handshake dropped"))
    tts_conn = _cartesia_ws_factory()
    stt = DeepgramStreamingSTT(api_key="sbx-dg-key", ws_connector=stt_conn, require_guardrail=True)
    tts = CartesiaStreamingTTS(api_key="sbx-ca-key", ws_connector=tts_conn, require_guardrail=True)
    host = _make_worker_host(stt=stt, tts=tts)
    mm, ctrl, runtime, _ = _make_openrouter_stack(allow_live=False, max_request_cost_usd=1.0)

    spec = _worker_spec(session_id="sess-partial-stt")
    with pytest.raises(SpeechProviderFailureError):
        await host.start_session(
            spec=spec,
            audio_source=_RecordingAudioSource(),
            model_manager=mm,
            guarded_runtime=runtime,
            guardrail_controller=ctrl,
            ownership_validator=lambda _s, g: g == 1,
        )
    assert stt_conn.calls == 1
    assert host.active_sessions_count == 0
    snap = ctrl.snapshot()
    assert snap["active_sessions"] == 0
    # Ambiguous WS handshake failure preserves conservative retention instead of $0.00
    assert snap["retained_ambiguous_usd"] == pytest.approx(0.038501)


@pytest.mark.asyncio
async def test_22_tts_startup_failure_cleans_up_acquired_resources(
    _block_external_network: Dict[str, int],
) -> None:
    stt_conn = _CountingWSConnector()
    tts_conn = _CountingWSConnector(fail_exc=asyncio.TimeoutError("tts ws timeout"))
    stt = DeepgramStreamingSTT(api_key="sbx-dg-key", ws_connector=stt_conn)
    tts = CartesiaStreamingTTS(api_key="sbx-ca-key", ws_connector=tts_conn, require_guardrail=True)
    host = _make_worker_host(stt=stt, tts=tts)

    def _sse(req_id: str, _req: httpx.Request) -> List[Tuple[float, bytes]]:
        return [
            (0.0, f'data: {{"id":"{req_id}","choices":[{{"index":0,"delta":{{"content":"First sentence ready."}},"finish_reason":"stop"}}]}}\n\n'.encode()),
            (0.0, f'data: {{"id":"{req_id}","choices":[],"usage":{{"prompt_tokens":80,"completion_tokens":15,"total_tokens":95}}}}\n\n'.encode()),
            (0.0, b"data: [DONE]\n\n"),
        ]

    mm, ctrl, runtime, _ = _make_openrouter_stack(allow_live=False, max_request_cost_usd=1.0, sse_builder=_sse)
    sess = await host.start_session(
        spec=_worker_spec(session_id="sess-tts-fail", tts_price=0.025, llm_mode_override=TransportMode.MOCK),
        audio_source=_RecordingAudioSource(),
        model_manager=mm,
        guarded_runtime=runtime,
        guardrail_controller=ctrl,
        ownership_validator=lambda _s, g: g == 1,
    )
    try:
        await sess._execute_voice_turn(user_text="hello", stt_delivery_ms=10.0)
        assert tts_conn.calls == 1
        assert len(tts._open_sockets) == 0
        assert tts._active_streams == 0
        assert ctrl.snapshot()["retained_ambiguous_usd"] >= 0.025
    finally:
        await sess.shutdown()
    assert ctrl.snapshot()["active_sessions"] == 0

    # Non-streaming _execute_voice_turn also uses GuardedOpenRouterRuntime + guarded TTS & cleans up
    sess_sync = await host.start_session(
        spec=_worker_spec(
            session_id="sess-tts-fail-sync",
            tts_price=0.025,
            enable_streaming_llm=False,
            llm_mode_override=TransportMode.MOCK,
        ),
        audio_source=_RecordingAudioSource(),
        model_manager=mm,
        guarded_runtime=runtime,
        guardrail_controller=ctrl,
        ownership_validator=lambda _s, g: g == 1,
    )
    try:
        await sess_sync._execute_voice_turn(user_text="hello", stt_delivery_ms=10.0)
        assert tts_conn.calls == 2
        assert len(tts._open_sockets) == 0
        assert tts._active_streams == 0
    finally:
        await sess_sync.shutdown()
    assert ctrl.snapshot()["active_sessions"] == 0


@pytest.mark.asyncio
async def test_23_and_27_guarded_worker_lifecycle_shutdown_and_safe_audit_trail(
    _block_external_network: Dict[str, int],
) -> None:
    stt_ws_queue = [
        json.dumps({"channel": {"alternatives": [{"transcript": "Check balance", "confidence": 0.99}]}, "is_final": True, "speech_final": True}),
    ]
    stt_conn = _CountingWSConnector(lambda: _CountingFakeWS(inbound_queue=stt_ws_queue))
    tts_conn = _cartesia_ws_factory()
    stt = DeepgramStreamingSTT(api_key="sk-or-secret-never-log-dg", ws_connector=stt_conn, require_guardrail=True)
    tts = CartesiaStreamingTTS(api_key="sk-or-secret-never-log-ca", ws_connector=tts_conn, require_guardrail=True)
    host = _make_worker_host(stt=stt, tts=tts)

    def _sse(req_id: str, _req: httpx.Request) -> List[Tuple[float, bytes]]:
        return [
            (0.0, f'data: {{"id":"{req_id}","choices":[{{"index":0,"delta":{{"content":"Your balance is ten dollars."}},"finish_reason":"stop"}}]}}\n\n'.encode()),
            (0.0, f'data: {{"id":"{req_id}","choices":[],"usage":{{"prompt_tokens":100,"completion_tokens":20,"total_tokens":120}}}}\n\n'.encode()),
            (0.0, b"data: [DONE]\n\n"),
        ]

    mm, ctrl, runtime, sse_transport = _make_openrouter_stack(allow_live=False, max_request_cost_usd=1.0, sse_builder=_sse)
    src = _RecordingAudioSource()
    sess = await host.start_session(
        spec=_worker_spec(session_id="sess-full-ok", tts_price=0.02, llm_mode_override=TransportMode.MOCK),
        audio_source=src,
        model_manager=mm,
        guarded_runtime=runtime,
        guardrail_controller=ctrl,
        ownership_validator=lambda _s, g: g == 1,
    )
    await sess.wait_for_turns(timeout_sec=3.0, expected_turns=1)
    assert stt_conn.calls == 1
    assert tts_conn.calls == 1
    assert sse_transport is not None and sse_transport.calls == 1
    assert len(sess.published_frames) >= 1
    assert len(sess.streaming_settlements) == 1
    assert sess.streaming_settlements[0].status == SettlementStatus.SETTLED

    await host.close_session(tenant_id="tenant-sbx-a", session_id="sess-full-ok", reason="TEST_DONE")
    assert len(tts._open_sockets) == 0
    assert stt._sessions == {}
    snap = ctrl.snapshot()
    assert snap["active_sessions"] == 0
    assert snap["confirmed_provider_spend_usd"] > 0.0
    assert snap["estimated_reserved_usd"] == 0.0

    # Scenario 27: Non-secret structured audit trail & 0 real network calls
    events = ctrl.audit_events
    assert any(e.provider == "deepgram" and e.settlement_outcome == "CONFIRMED" for e in events)
    assert any(e.provider == "openrouter" and e.reservation_id for e in events)
    assert any(e.provider == "cartesia" and e.settlement_outcome == "CONFIRMED" for e in events)
    serialized_audit = json.dumps([e.__dict__ for e in events])
    assert "sk-or-" not in serialized_audit
    assert "never-log" not in serialized_audit
    assert _block_external_network["ws_real_dials"] == 0
    assert _block_external_network["http_real_sends"] == 0


@pytest.mark.asyncio
async def test_24_barge_in_preserves_3c4e_generation_fence_under_guardrails(
    _block_external_network: Dict[str, int],
) -> None:
    stt_ws_queue = [
        json.dumps({"channel": {"alternatives": [{"transcript": "Tell a story", "confidence": 0.99}]}, "is_final": True, "speech_final": True}),
    ]
    stt_conn = _CountingWSConnector(lambda: _CountingFakeWS(inbound_queue=stt_ws_queue))
    pcm_b64 = base64.b64encode(_pcm20ms(24000, 900)).decode()

    def _slow_tts_on_send(msg: str) -> List[str]:
        obj = json.loads(msg)
        cid = obj["context_id"]
        if obj.get("cancel"):
            return [json.dumps({"context_id": cid, "done": True})]
        return [json.dumps({"context_id": cid, "data": pcm_b64, "done": False}) for _ in range(4)]

    tts_conn = _CountingWSConnector(lambda: _CountingFakeWS(scripted_on_send=_slow_tts_on_send))
    stt = DeepgramStreamingSTT(api_key="sbx-dg-key", ws_connector=stt_conn)
    tts = CartesiaStreamingTTS(api_key="sbx-ca-key", ws_connector=tts_conn, require_guardrail=True)
    host = _make_worker_host(stt=stt, tts=tts)

    def _sse(req_id: str, _req: httpx.Request) -> List[Tuple[float, bytes]]:
        return [
            (0.01, f'data: {{"id":"{req_id}","choices":[{{"index":0,"delta":{{"content":"First part."}}}}]}}\n\n'.encode()),
            (0.25, f'data: {{"id":"{req_id}","choices":[{{"index":0,"delta":{{"content":" Second part."}},"finish_reason":"stop"}}]}}\n\n'.encode()),
            (0.0, f'data: {{"id":"{req_id}","choices":[],"usage":{{"prompt_tokens":50,"completion_tokens":10,"total_tokens":60}}}}\n\n'.encode()),
            (0.0, b"data: [DONE]\n\n"),
        ]

    mm, ctrl, runtime, _ = _make_openrouter_stack(allow_live=False, max_request_cost_usd=1.0, sse_builder=_sse)
    src = _RecordingAudioSource(slow_delay_sec=0.05)
    sess = await host.start_session(
        spec=_worker_spec(session_id="sess-barge-2e", tts_price=0.03, llm_mode_override=TransportMode.MOCK),
        audio_source=src,
        model_manager=mm,
        guarded_runtime=runtime,
        guardrail_controller=ctrl,
        ownership_validator=lambda _s, g: g == 1,
    )
    await asyncio.wait_for(src.first_frame_evt.wait(), timeout=2.0)
    pre_epoch = sess.bridge.current_epoch
    count_at_barge = len(src.frames)
    breakdown = await sess.trigger_barge_in(reason="BARGE_2E")
    assert sess.bridge.current_epoch > pre_epoch
    assert breakdown.total_barge_in_ms < 1000.0
    await asyncio.sleep(0.05)
    # Zero post-barge-in frames leaked to audio_source after epoch invalidation completed
    assert len(src.frames) <= count_at_barge + 1
    assert ctrl.snapshot()["retained_ambiguous_usd"] > 0.0
    await host.close_session(tenant_id="tenant-sbx-a", session_id="sess-barge-2e")


@pytest.mark.asyncio
async def test_25_and_26_offline_mock_works_and_live_only_blocks_mock_or_injected(
    _block_external_network: Dict[str, int],
) -> None:
    # Scenario 25: Standard offline INJECTED adapters without guardrails still work seamlessly
    ca_offline = CartesiaStreamingTTS(
        api_key="offline-key",
        ws_connector=_cartesia_ws_factory(),
    )
    assert ca_offline.transport_mode == TransportMode.INJECTED

    # Scenario 26: Qualification require_live_only=True rejects MOCK and INJECTED BEFORE connecting
    mock_stt = _FakeDummyMockSTT()
    injected_tts = CartesiaStreamingTTS(api_key="offline-key", ws_connector=_cartesia_ws_factory())
    host = _make_worker_host(stt=mock_stt, tts=injected_tts, allow_mock=True)
    mm, ctrl, runtime, _ = _make_openrouter_stack(allow_live=True, max_request_cost_usd=1.0)
    env = {"REAL_PROVIDER_BENCHMARKS_ENABLED": "true", "NEXUS_PHASE3C4B_LIVE_AUTHORIZED": "true"}

    with pytest.raises(QualificationGuardrailError) as exc:
        await host.start_session(
            spec=WorkerSessionSpec(
                tenant_id="tenant-sbx-a",
                agent_id="a1",
                session_id="sess-live-only-block",
                correlation_id="c-lob",
                principal_id="u1",
                stt_engine_id="mock-stt",
                tts_engine_id="cartesia-sonic3",
                tts_voice_id="v1",
                model_id="openai/gpt-4o-mini",
                credential_mode="CENTRAL",
                require_live_only=True,
                tts_pricing_usd_per_request=0.02,
                env_mapping=env,
            ),
            audio_source=_RecordingAudioSource(),
            model_manager=mm,
            guarded_runtime=runtime,
            guardrail_controller=ctrl,
            ownership_validator=lambda _s, g: g == 1,
        )
    assert exc.value.code == GuardrailErrorCode.MOCK_FALLBACK_PROHIBITED
    assert _block_external_network["ws_real_dials"] == 0
    assert _block_external_network["http_real_sends"] == 0
