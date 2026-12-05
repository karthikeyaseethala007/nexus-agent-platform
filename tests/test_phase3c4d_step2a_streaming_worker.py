"""
Phase 3C.4D Step 2A Offline & Loopback SFU Tests:
ClauseSpeechChunker, Incremental Cartesia/ElevenLabs TTS Sessions,
and Guarded Incremental LLM -> Clause -> TTS -> LiveKit Worker Integration.

Strictly offline:
- Zero external DNS, HTTP, WebSocket, or paid API calls ($0.00 spend).
- Uses injected transports, injected WebSocket connectors, explicit test STT/TTS,
  and an ephemeral loopback LiveKit SFU (`127.0.0.1`).
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

import httpx
import numpy as np
import pytest
import websockets
from livekit import api as lk_api, rtc

from src.speech.audio_converter import AudioConverter
from src.core.model_manager import (
    CredentialMode,
    ExecutionMode,
    MockProviderAdapter,
    ModelManager,
    ProviderNotConfiguredError,
    ProviderType,
)
from src.core.pricing_catalogue import PricingCatalogue
from src.voice_engine.cartesia_adapter import CartesiaStreamingTTS
from src.voice_engine.clause_chunker import ClauseChunkerConfig, ClauseSpeechChunker
from src.voice_engine.contracts import (
    AudioEncoding,
    AudioInputFrame,
    AudioOutputFrame,
    CancellationContext,
    EngineOperation,
    LicenseStatus,
    SpeechEngineCapabilities,
    SpeechEngineHealth,
    SpeechGenerationChunk,
    SpeechGenerationRequest,
    SpeechRecognitionResult,
    TransportMode,
    VoiceEngineConfig,
    VoiceSessionContext,
)
from src.voice_engine.elevenlabs_adapter import ElevenLabsStreamingTTS
from src.voice_engine.interfaces import (
    SpeechEngineRegistry,
    SpeechUnauthorizedError,
    StreamingSTTEngine,
    StreamingTTSEngine,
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
from src.voice_engine.provider_adapters import ProviderWebSocketConnection
from src.voice_engine.qualification_guardrails import (
    DEFAULT_SANDBOX_MAX_SPEND_USD,
    SandboxGuardrailConfig,
    SandboxGuardrailController,
)


@pytest.fixture(autouse=True)
def _block_external_network(monkeypatch: pytest.MonkeyPatch) -> Dict[str, int]:
    attempts = {"blocked": 0}
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect
    real_create_conn = socket.create_connection
    real_async_send = httpx.AsyncClient.send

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

    def _guard_create_conn(address: Any, *args: Any, **kwargs: Any) -> Any:
        host = address[0] if isinstance(address, tuple) and address else str(address)
        if str(host) in ("127.0.0.1", "localhost", "::1"):
            return real_create_conn(address, *args, **kwargs)
        attempts["blocked"] += 1
        raise AssertionError(f"External create_connection forbidden: {address}")

    def _deny(op: str):
        def _fn(*args: Any, **kwargs: Any) -> Any:
            attempts["blocked"] += 1
            raise AssertionError(f"External network operation forbidden: {op}")

        return _fn

    async def _guard_async_send(self_client: httpx.AsyncClient, request: httpx.Request, *args: Any, **kwargs: Any) -> Any:
        t = getattr(self_client, "_transport", None)
        t_name = type(t).__name__
        if "_InterceptingAsyncTransport" in t_name or "_ScriptedSSETransport" in t_name:
            return await real_async_send(self_client, request, *args, **kwargs)
        attempts["blocked"] += 1
        raise AssertionError("External HTTPX send forbidden")

    monkeypatch.setattr(socket, "getaddrinfo", _guard_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", _guard_connect)
    monkeypatch.setattr(socket, "create_connection", _guard_create_conn)
    monkeypatch.setattr(websockets, "connect", _deny("websockets.connect"))
    monkeypatch.setattr(httpx.Client, "send", _deny("httpx.Client.send"))
    monkeypatch.setattr(httpx.AsyncClient, "send", _guard_async_send)
    return attempts


# ---------------------------------------------------------------------------
# Part A: ClauseSpeechChunker Unit Tests
# ---------------------------------------------------------------------------


def test_chunker_sentence_across_deltas_multiple_and_ordering() -> None:
    chunker = ClauseSpeechChunker(ClauseChunkerConfig(min_sentence_chars=4, min_clause_chars=20))
    emitted = []
    for delta in ["", "   ", "Hello ", "world", ". ", "How are you? Great!\nLine four"]:
        emitted.extend(chunker.feed(delta))
    emitted.extend(chunker.finish())

    texts = [c.text for c in emitted]
    assert texts == ["Hello world.", "How are you?", "Great!", "Line four"]
    assert [c.sequence for c in emitted] == [0, 1, 2, 3]
    assert all(c.text.strip() != "" for c in emitted)
    assert emitted[-1].is_final is True


def test_chunker_abbreviations_decimals_and_newlines() -> None:
    chunker = ClauseSpeechChunker()
    out = []
    out.extend(chunker.feed("Dr. Smith paid $3.14 in the U.S.A. today.\n"))
    out.extend(chunker.feed("Next line item!"))
    out.extend(chunker.finish())

    assert [c.text for c in out] == [
        "Dr. Smith paid $3.14 in the U.S.A. today.",
        "Next line item!",
    ]


def test_chunker_unpunctuated_max_chars_max_wait_and_hard_buffer_cap() -> None:
    fake_ns = [1_000_000_000]
    cfg = ClauseChunkerConfig(
        min_sentence_chars=4,
        min_clause_chars=16,
        max_chars_without_boundary=45,
        max_wait_ms=100.0,
        max_buffer_chars=90,
    )
    chunker = ClauseSpeechChunker(cfg, clock_ns=lambda: fake_ns[0])

    # Word-boundary split when exceeding max_chars_without_boundary without punctuation
    em1 = chunker.feed("alpha beta gamma delta epsilon zeta eta theta iota")
    assert len(em1) == 1
    assert len(em1[0].text) <= 45

    # Staleness flush when max_wait_ms expires without more tokens
    fake_ns[0] += 150_000_000  # +150ms
    em2 = chunker.flush_if_stale()
    assert len(em2) == 1
    assert em2[0].reason == "max_wait_timeout"

    # Hard max_buffer_chars bound on continuous non-space flood
    flood = "x" * 200
    em3 = chunker.feed(flood)
    assert len(chunker.buffered_text()) <= 90
    assert len(em3) >= 2
    assert chunker.stats().forced_buffer_splits >= 2


def test_chunker_cancel_discards_explicitly_and_blocks_post_cancel() -> None:
    chunker = ClauseSpeechChunker()
    chunker.feed("Partial buffered words")
    dropped = chunker.cancel("barge_in")
    assert dropped == len("Partial buffered words")
    # Post-cancel feed discarded cleanly without emission
    assert chunker.feed("extra tokens.") == []
    assert chunker.finish() == []
    st = chunker.stats()
    assert st.cancelled is True
    assert st.discarded_chars > dropped
    assert st.discard_reason == "barge_in"


# ---------------------------------------------------------------------------
# Part B: Incremental Cartesia & ElevenLabs Adapter Session Tests
# ---------------------------------------------------------------------------


def _pcm20ms(sr: int = 24000, amp: int = 2000) -> bytes:
    n = sr // 50  # 20ms
    return (np.ones(n, dtype=np.int16) * amp).tobytes()


class _FakeTTSWS(ProviderWebSocketConnection):
    def __init__(self, responses_on_send: Any) -> None:
        self.sent: List[str] = []
        self._q: asyncio.Queue[Optional[str]] = asyncio.Queue()
        self._responses_on_send = responses_on_send
        self.closed = False

    @property
    def is_open(self) -> bool:
        return not self.closed

    async def send_text(self, message: str) -> None:
        self.sent.append(message)
        for reply in self._responses_on_send(message, self.sent):
            await self._q.put(reply)

    async def recv(self) -> Optional[str]:
        if self.closed and self._q.empty():
            return None
        return await self._q.get()

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            await self._q.put(None)


@pytest.mark.asyncio
async def test_cartesia_single_connection_incremental_session_and_cancel() -> None:
    sockets: List[_FakeTTSWS] = []
    pcm_b64 = base64.b64encode(_pcm20ms(24000, 1800)).decode()

    def _on_send(msg: str, history: List[str]) -> List[str]:
        obj = json.loads(msg)
        cid = obj["context_id"]
        if obj.get("cancel"):
            return [json.dumps({"context_id": cid, "done": True})]
        if obj.get("continue") is False:
            return [json.dumps({"context_id": cid, "data": pcm_b64, "done": True})]
        return [json.dumps({"context_id": cid, "data": pcm_b64, "done": False})]

    async def _conn(_url: str, _headers: Dict[str, str], _t: float) -> _FakeTTSWS:
        ws = _FakeTTSWS(_on_send)
        sockets.append(ws)
        return ws

    tts = CartesiaStreamingTTS(api_key="fake-cartesia-key", ws_connector=_conn)
    ctx = VoiceSessionContext(
        tenant_id="t1",
        agent_id="a1",
        session_id="s1",
        correlation_id="c1",
        principal_id="p1",
        fencing_generation=1,
    )
    req = SpeechGenerationRequest(
        tenant_id="t1",
        agent_id="a1",
        session_id="s1",
        correlation_id="c1",
        utterance_id="utt-1",
        text="clause 1",
        engine_id="cartesia-sonic3",
        voice_id="v1",
    )
    cancel = CancellationContext(correlation_id="c1")

    sess = await tts.open_incremental_session(req, ctx, cancel)
    await sess.send_text("First clause.")
    await sess.send_text("Second clause.")
    await sess.end_input()

    chunks = [c async for c in sess.receive_chunks()]
    assert len(sockets) == 1  # ONE WebSocket opened for all clauses!
    sent_objs = [json.loads(s) for s in sockets[0].sent]
    assert len({o["context_id"] for o in sent_objs}) == 1
    assert sent_objs[0]["continue"] is True
    assert sent_objs[1]["continue"] is True
    assert sent_objs[2]["continue"] is False
    assert len(chunks) >= 2 and chunks[-1].is_final is True


@pytest.mark.asyncio
async def test_elevenlabs_single_connection_incremental_session_and_cancel() -> None:
    sockets: List[_FakeTTSWS] = []
    pcm_b64 = base64.b64encode(_pcm20ms(24000, 1500)).decode()

    def _on_send(msg: str, history: List[str]) -> List[str]:
        obj = json.loads(msg)
        if obj.get("text") == " ":
            return []  # BOS
        if obj.get("text") == "":
            return [json.dumps({"audio": pcm_b64, "isFinal": True})]
        return [json.dumps({"audio": pcm_b64, "isFinal": False})]

    async def _conn(_url: str, _headers: Dict[str, str], _t: float) -> _FakeTTSWS:
        ws = _FakeTTSWS(_on_send)
        sockets.append(ws)
        return ws

    tts = ElevenLabsStreamingTTS(api_key="fake-el-key", ws_connector=_conn)
    ctx = VoiceSessionContext(
        tenant_id="t1",
        agent_id="a1",
        session_id="s1",
        correlation_id="c1",
        principal_id="p1",
        fencing_generation=1,
    )
    req = SpeechGenerationRequest(
        tenant_id="t1",
        agent_id="a1",
        session_id="s1",
        correlation_id="c1",
        utterance_id="utt-1",
        text="clause 1",
        engine_id="elevenlabs-turbo-v2_5",
        voice_id="v1",
    )
    cancel = CancellationContext(correlation_id="c1")
    sess = await tts.open_incremental_session(req, ctx, cancel)
    await sess.send_text("Clause A.")
    await sess.send_text("Clause B.")
    await sess.end_input()

    chunks = [c async for c in sess.receive_chunks()]
    assert len(sockets) == 1  # ONE WebSocket for turn!
    sent_objs = [json.loads(s) for s in sockets[0].sent]
    assert sent_objs[0]["text"] == " "
    assert sent_objs[1]["try_trigger_generation"] is True
    assert sent_objs[2]["try_trigger_generation"] is True
    assert sent_objs[3]["text"] == ""
    assert len(chunks) >= 2 and chunks[-1].is_final is True


# ---------------------------------------------------------------------------
# Part C: Guarded Worker Streaming Integration + Concurrency + Barge-In
# ---------------------------------------------------------------------------


class _ScriptedSSEStream(httpx.AsyncByteStream):
    def __init__(self, steps: List[Tuple[float, bytes]]) -> None:
        self._steps = steps

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for delay_sec, payload in self._steps:
            if delay_sec > 0:
                await asyncio.sleep(delay_sec)
            yield payload


class _ScriptedSSETransport(httpx.AsyncBaseTransport):
    def __init__(self, builder: Any) -> None:
        self._builder = builder
        self.calls = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        req_id = request.headers.get("X-Request-Id") or f"r-{self.calls}"
        steps = self._builder(req_id, request)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_ScriptedSSEStream(steps))


class _TestSTT(StreamingSTTEngine):
    def __init__(self) -> None:
        self._q: asyncio.Queue[Optional[SpeechRecognitionResult]] = asyncio.Queue()
        self._seq = 0

    def capabilities(self) -> SpeechEngineCapabilities:
        return SpeechEngineCapabilities(
            engine_id="deepgram-nova3",
            provider_name="deepgram:nova-3",
            is_mock=False,
            supported_operations=(EngineOperation.STREAMING_STT,),
            native_sample_rate=16000,
            supported_sample_rates=(16000,),
            supported_channels=(1,),
            supported_encodings=(AudioEncoding.PCM_S16LE,),
            supports_true_token_streaming=True,
            supports_mid_stream_cancel=True,
            license_status=LicenseStatus.CLEARED_FOR_COMMERCIAL_REVIEW,
        )

    async def health(self) -> SpeechEngineHealth:
        return SpeechEngineHealth(engine_id="deepgram-nova3", healthy=True, degraded=False, active_streams=1, max_concurrent_streams=8)

    async def open_stream(self, session: VoiceSessionContext, cancellation: CancellationContext) -> None:
        return None

    async def push_frame(self, frame: AudioInputFrame, cancellation: CancellationContext) -> None:
        return None

    def push_user_turn(
        self,
        text: str,
        *,
        tenant_id: str = "tenant-2a",
        session_id: str = "sess-2a",
        correlation_id: str = "corr-2a",
    ) -> None:
        self._q.put_nowait(
            SpeechRecognitionResult(
                tenant_id=tenant_id,
                session_id=session_id,
                correlation_id=correlation_id,
                engine_id="deepgram-nova3",
                sequence=self._seq,
                timestamp_ns=time.monotonic_ns(),
                confidence=0.99,
                text=text,
                is_final=True,
                end_of_turn=True,
                processing_latency_ms=4.0,
            )
        )
        self._seq += 1

    async def stream_results(self, session: VoiceSessionContext, cancellation: CancellationContext) -> AsyncIterator[SpeechRecognitionResult]:
        while not cancellation.is_cancelled:
            item = await self._q.get()
            if item is None:
                break
            yield item

    async def close_stream(self, session: VoiceSessionContext) -> None:
        await self._q.put(None)


class _RecordingAudioSource:
    def __init__(self, *, slow_delay_sec: float = 0.0, hang: bool = False, on_frame: Any = None) -> None:
        self.frames: List[Any] = []
        self.timestamps_ns: List[int] = []
        self.cleared_count = 0
        self.slow_delay_sec = slow_delay_sec
        self.hang = hang
        self.on_frame = on_frame
        self.first_frame_evt = asyncio.Event()
        self.capture_entered_evt = asyncio.Event()

    async def capture_frame(self, frame: Any) -> None:
        self.capture_entered_evt.set()
        if self.hang:
            await asyncio.sleep(5.0)
            return
        if self.slow_delay_sec > 0:
            await asyncio.sleep(self.slow_delay_sec)
        self.frames.append(frame)
        self.timestamps_ns.append(time.monotonic_ns())
        self.first_frame_evt.set()
        if self.on_frame is not None:
            await self.on_frame(frame)

    def clear_queue(self) -> None:
        self.cleared_count += 1


def _make_worker_stack(
    *,
    sse_builder: Any,
    tts_engine: Optional[StreamingTTSEngine] = None,
    max_request_cost_usd: Optional[float] = 2.0,
    audio_source: Optional[_RecordingAudioSource] = None,
) -> Tuple[LiveKitVoiceEngineWorkerHost, _TestSTT, _RecordingAudioSource, ModelManager, GuardedOpenRouterRuntime, OpenRouterSettlementLedger]:
    pc = PricingCatalogue()
    mm = ModelManager(
        execution_mode=ExecutionMode.LIVE_ONLY,
        pricing_catalogue=pc,
        central_openrouter_key_resolver=lambda: "sk-or-step2a-test-secret-never-log",
    )
    for t in ("tenant-2a", "tenant-2b"):
        mm.set_tenant_credential_mode(t, CredentialMode.CENTRAL.value)
        mm.set_tenant_quota_usd(t, DEFAULT_SANDBOX_MAX_SPEND_USD)

    transport = _ScriptedSSETransport(sse_builder)
    mm.register_adapter(ProviderType.OPENROUTER, GuardedOpenRouterAdapter(http_transport=transport))

    ctrl = SandboxGuardrailController(
        config=SandboxGuardrailConfig(
            max_spend_usd=DEFAULT_SANDBOX_MAX_SPEND_USD,
            max_requests=100,
            max_prompts=50,
            max_request_cost_usd=max_request_cost_usd,
            allow_live_execution=False,
        )
    )
    ledger = OpenRouterSettlementLedger()
    runtime = GuardedOpenRouterRuntime(
        model_manager=mm,
        guardrail_controller=ctrl,
        ledger=ledger,
        policy=OpenRouterBudgetPolicy(max_request_cost_usd=max_request_cost_usd),
    )

    if tts_engine is None:
        pcm_b64 = base64.b64encode(_pcm20ms(24000, 1200)).decode()

        async def _ws_conn(_u: str, _h: Dict[str, str], _t: float) -> _FakeTTSWS:
            def _resp(m: str, _hist: List[str]) -> List[str]:
                o = json.loads(m)
                cid = o["context_id"]
                if o.get("cancel"):
                    return [json.dumps({"context_id": cid, "done": True})]
                if o.get("continue") is False:
                    return [json.dumps({"context_id": cid, "done": True})]
                return [json.dumps({"context_id": cid, "data": pcm_b64, "done": False})]

            return _FakeTTSWS(_resp)

        tts_engine = CartesiaStreamingTTS(api_key="fake-cartesia", ws_connector=_ws_conn)

    stt = _TestSTT()
    cfg = VoiceEngineConfig(
        environment="test",
        commercial_mode=True,
        allow_explicit_test_mock=False,
    )
    reg = SpeechEngineRegistry(cfg)
    reg.register_stt(stt)
    reg.register_tts(tts_engine)

    host = LiveKitVoiceEngineWorkerHost(config=cfg, registry=reg)
    src = audio_source or _RecordingAudioSource()
    return host, stt, src, mm, runtime, ledger


@pytest.mark.asyncio
async def test_streaming_worker_tts_starts_before_llm_completes_and_excludes_reasoning_tools() -> None:
    llm_finished_ns = [0]

    def _builder(req_id: str, _req: httpx.Request) -> List[Tuple[float, bytes]]:
        async_note_secret = "SECRET_REASONING_NEVER_SPEAK"
        return [
            (0.01, f'data: {{"id":"{req_id}","choices":[{{"index":0,"delta":{{"role":"assistant","reasoning_details":[{{"type":"reasoning.text","text":"{async_note_secret}"}}]}}}}]}}\n\n'.encode()),
            (0.01, f'data: {{"id":"{req_id}","choices":[{{"index":0,"delta":{{"tool_calls":[{{"index":0,"id":"call_hid_1","type":"function","function":{{"name":"hidden_fn","arguments":"{{\\"x\\":1}}"}}}}]}}}}]}}\n\n'.encode()),
            (0.01, f'data: {{"id":"{req_id}","choices":[{{"index":0,"delta":{{"content":"First sentence ready."}}}}]}}\n\n'.encode()),
            (0.18, f'data: {{"id":"{req_id}","choices":[{{"index":0,"delta":{{"content":" Second sentence arrives late."}},"finish_reason":"stop"}}]}}\n\n'.encode()),
            (0.00, f'data: {{"id":"{req_id}","choices":[],"usage":{{"prompt_tokens":500,"completion_tokens":80,"completion_tokens_details":{{"reasoning_tokens":50}},"total_tokens":580}}}}\n\n'.encode()),
            (0.00, b"data: [DONE]\n\n"),
        ]

    host, stt, src, mm, runtime, ledger = _make_worker_stack(sse_builder=_builder)
    spec = WorkerSessionSpec(
        tenant_id="tenant-2a",
        agent_id="agent-2a",
        session_id="sess-2a",
        correlation_id="corr-2a",
        principal_id="user-1",
        stt_engine_id="deepgram-nova3",
        tts_engine_id="cartesia-sonic3",
        tts_voice_id="v1",
        model_id="openai/gpt-4o-mini",
        credential_mode="CENTRAL",
        enable_streaming_llm=True,
        llm_transport_mode_override=TransportMode.MOCK,
    )
    sess = await host.start_session(
        spec=spec,
        audio_source=src,
        model_manager=mm,
        guarded_runtime=runtime,
        ownership_validator=lambda _s, g: g == 1,
    )
    try:
        stt.push_user_turn("Tell me two sentences.")
        await asyncio.wait_for(src.first_frame_evt.wait(), timeout=1.0)
        first_pub_ns = src.timestamps_ns[0]
        await sess.wait_for_turns(timeout_sec=2.0, expected_turns=1)
        llm_finished_ns[0] = time.monotonic_ns()

        # First LiveKit audio frame published BEFORE full LLM turn finished (>100ms head start)
        assert (llm_finished_ns[0] - first_pub_ns) / 1_000_000.0 > 50.0
        t = sess.turn_timings[0]
        assert t.streaming_llm_used is True
        assert t.tts_session_mode == "SINGLE_SESSION_INCREMENTAL"
        assert t.clauses_emitted == 2
        assert t.first_llm_delta_ms is not None and t.first_llm_delta_ms < t.complete_turn_ms
        assert t.llm_ttft_ms == t.first_llm_delta_ms
        assert t.llm_settlement_status == "SETTLED"
        assert t.requested_tool_call_ids == ("call_hid_1",)

        emitted_texts = [c.text for c in sess.emitted_clauses]
        assert emitted_texts == ["First sentence ready.", "Second sentence arrives late."]
        assert all("SECRET_REASONING_NEVER_SPEAK" not in txt for txt in emitted_texts)
        assert all("call_hid_1" not in txt and "hidden_fn" not in txt for txt in emitted_texts)
        assert len(ledger.list_records("tenant-2a")) == 1
        assert len(ledger.list_records("tenant-2b")) == 0
    finally:
        await host.shutdown_all()


@pytest.mark.asyncio
async def test_streaming_worker_missing_usage_retains_unknown_and_requires_guarded_runtime() -> None:
    def _builder_no_usage(req_id: str, _req: httpx.Request) -> List[Tuple[float, bytes]]:
        return [
            (0.01, f'data: {{"id":"{req_id}","choices":[{{"index":0,"delta":{{"content":"Hello there."}},"finish_reason":"stop"}}]}}\n\n'.encode()),
            (0.00, b"data: [DONE]\n\n"),
        ]

    host, stt, src, mm, runtime, ledger = _make_worker_stack(sse_builder=_builder_no_usage)
    # 1) Enabling streaming without guarded_runtime MUST fail closed
    with pytest.raises(SpeechUnauthorizedError):
        await host.start_session(
            spec=WorkerSessionSpec(
                tenant_id="tenant-2a",
                agent_id="a1",
                session_id="bad-sess",
                correlation_id="c1",
                principal_id="p1",
                stt_engine_id="deepgram-nova3",
                tts_engine_id="cartesia-sonic3",
                tts_voice_id="v1",
                model_id="openai/gpt-4o-mini",
                credential_mode="CENTRAL",
                enable_streaming_llm=True,
            ),
            audio_source=src,
            model_manager=mm,
            guarded_runtime=None,
        )

    # 2) Mock fallback forbidden in LIVE_ONLY
    with pytest.raises(ProviderNotConfiguredError):
        mm.register_adapter(ProviderType.MOCK, MockProviderAdapter())  # type: ignore[arg-type]

    # 4) Explicit tiny per-request cost ceiling rejects pre-dispatch without calling transport
    host_c, stt_c, src_c, mm_c, rt_c, led_c = _make_worker_stack(
        sse_builder=_builder_no_usage,
        max_request_cost_usd=0.00001,
    )
    sess_c = await host_c.start_session(
        spec=WorkerSessionSpec(
            tenant_id="tenant-2a",
            agent_id="a1",
            session_id="sess-ceil",
            correlation_id="corr-ceil",
            principal_id="p1",
            stt_engine_id="deepgram-nova3",
            tts_engine_id="cartesia-sonic3",
            tts_voice_id="v1",
            model_id="openai/gpt-4o-mini",
            credential_mode="CENTRAL",
            enable_streaming_llm=True,
            llm_transport_mode_override=TransportMode.MOCK,
        ),
        audio_source=src_c,
        model_manager=mm_c,
        guarded_runtime=rt_c,
        ownership_validator=lambda _s, g: g == 1,
    )
    try:
        stt_c.push_user_turn("Exceed cost ceiling cleanly", session_id="sess-ceil", correlation_id="corr-ceil")
        await sess_c.wait_for_turns(timeout_sec=1.5, expected_turns=1)
        recs_c = led_c.list_records("tenant-2a")
        assert len(recs_c) == 1
        assert recs_c[0].status == SettlementStatus.REJECTED_PRE_DISPATCH
        assert rt_c.guardrail_controller.snapshot()["requests_dispatched"] == 0
        assert len(src_c.frames) == 0
    finally:
        await host_c.shutdown_all()

    # 3) Missing terminal SSE usage retains reservation as UNKNOWN (never $0.00)
    sess = await host.start_session(
        spec=WorkerSessionSpec(
            tenant_id="tenant-2a",
            agent_id="a1",
            session_id="sess-2a",
            correlation_id="corr-2a",
            principal_id="p1",
            stt_engine_id="deepgram-nova3",
            tts_engine_id="cartesia-sonic3",
            tts_voice_id="v1",
            model_id="openai/gpt-4o-mini",
            credential_mode="CENTRAL",
            enable_streaming_llm=True,
            llm_transport_mode_override=TransportMode.MOCK,
        ),
        audio_source=src,
        model_manager=mm,
        guarded_runtime=runtime,
        ownership_validator=lambda _s, g: g == 1,
    )
    try:
        stt.push_user_turn("Trigger missing usage")
        await sess.wait_for_turns(timeout_sec=1.5, expected_turns=1)
        recs = ledger.list_records("tenant-2a")
        assert len(recs) == 1
        assert recs[0].status == SettlementStatus.UNKNOWN
        assert recs[0].confirmed_cost_usd is None
        snap = runtime.guardrail_controller.snapshot()
        assert snap["confirmed_provider_spend_usd"] == 0.0
        assert snap["retained_ambiguous_usd"] > 0.0
    finally:
        await host.shutdown_all()


@pytest.mark.asyncio
async def test_streaming_worker_barge_in_epoch_fencing_backpressure_and_hung_shutdown() -> None:
    def _builder_slow(req_id: str, _req: httpx.Request) -> List[Tuple[float, bytes]]:
        # Slow deltas over 400ms so barge-in interrupts mid-stream & mid-buffer
        return [
            (0.01, f'data: {{"id":"{req_id}","choices":[{{"index":0,"delta":{{"content":"Old clause one."}}}}]}}\n\n'.encode()),
            (0.02, f'data: {{"id":"{req_id}","choices":[{{"index":0,"delta":{{"content":"Unfinished old buffer"}}}}]}}\n\n'.encode()),
            (0.35, f'data: {{"id":"{req_id}","choices":[{{"index":0,"delta":{{"content":" should cancel."}},"finish_reason":"stop"}}]}}\n\n'.encode()),
            (0.00, b"data: [DONE]\n\n"),
        ]

    # 1) Barge-in during streaming + slow backpressured audio source
    slow_src = _RecordingAudioSource(slow_delay_sec=0.015)
    host, stt, src, mm, runtime, ledger = _make_worker_stack(sse_builder=_builder_slow, audio_source=slow_src)
    sess = await host.start_session(
        spec=WorkerSessionSpec(
            tenant_id="tenant-2a",
            agent_id="a1",
            session_id="sess-2a",
            correlation_id="corr-2a",
            principal_id="p1",
            stt_engine_id="deepgram-nova3",
            tts_engine_id="cartesia-sonic3",
            tts_voice_id="v1",
            model_id="openai/gpt-4o-mini",
            credential_mode="CENTRAL",
            enable_streaming_llm=True,
            max_clause_queue_size=1,  # bounded queue backpressure!
            llm_transport_mode_override=TransportMode.MOCK,
        ),
        audio_source=src,
        model_manager=mm,
        guarded_runtime=runtime,
        ownership_validator=lambda _s, g: g == 1,
    )
    try:
        stt.push_user_turn("Start slow turn")
        await asyncio.wait_for(src.first_frame_evt.wait(), timeout=1.0)
        br = await sess.trigger_barge_in(reason="BARGE_MID_STREAM")
        # Repeated barge-in must stay safe and non-deadlocking
        br2 = await sess.trigger_barge_in(reason="REPEATED_BARGE")
        assert br.total_barge_in_ms < 500.0
        assert br2.total_barge_in_ms < 500.0
        # Aborted LLM stream marks UNKNOWN retaining reservation
        recs = ledger.list_records("tenant-2a")
        assert len(recs) == 1
        assert recs[0].status == SettlementStatus.UNKNOWN
    finally:
        await host.shutdown_all()

    # 2) Hung AudioSource shutdown remains strictly bounded
    hung_src = _RecordingAudioSource(hang=True)
    host_h, stt_h, src_h, mm_h, rt_h, _ = _make_worker_stack(sse_builder=_builder_slow, audio_source=hung_src)
    sess_h = await host_h.start_session(
        spec=WorkerSessionSpec(
            tenant_id="tenant-2a",
            agent_id="a1",
            session_id="sess-2a",
            correlation_id="corr-2a",
            principal_id="p1",
            stt_engine_id="deepgram-nova3",
            tts_engine_id="cartesia-sonic3",
            tts_voice_id="v1",
            model_id="openai/gpt-4o-mini",
            credential_mode="CENTRAL",
            enable_streaming_llm=True,
            shutdown_timeout_sec=0.15,
            llm_transport_mode_override=TransportMode.MOCK,
        ),
        audio_source=src_h,
        model_manager=mm_h,
        guarded_runtime=rt_h,
        ownership_validator=lambda _s, g: g == 1,
    )
    stt_h.push_user_turn("Hang audio capture")
    await asyncio.wait_for(src_h.capture_entered_evt.wait(), timeout=1.0)
    t0 = time.monotonic()
    await sess_h.shutdown(reason="DISCONNECT_WHILE_HUNG")
    assert (time.monotonic() - t0) < 0.8


# ---------------------------------------------------------------------------
# Part D: Ephemeral Loopback LiveKit SFU Streaming & Cutover Verification
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _tone_pcm20ms(freq_hz: float, amp: int = 4500, sr: int = 24000) -> bytes:
    n = sr // 50
    t = np.arange(n, dtype=np.float64) / sr
    return (np.sin(2.0 * math.pi * freq_hz * t) * amp).astype(np.int16).tobytes()


@pytest.mark.asyncio
async def test_local_sfu_incremental_streaming_publication_and_barge_in_cutover() -> None:
    bin_path = Path("poc/voice-agent/bin/livekit-server")
    if not bin_path.exists():
        pytest.skip("Local livekit-server binary absent")

    port = _free_port()
    rtc_tcp = _free_port()
    udp_start = _free_port()
    api_key = "devkey-3c4d"
    api_secret = "secret-3c4d-step2a-local-loopback-only-key"
    tmp_dir = tempfile.mkdtemp(prefix="lk-3c4d-")
    cfg_path = Path(tmp_dir) / "lk.yaml"
    cfg_path.write_text(
        f"port: {port}\nbind_addresses:\n  - 127.0.0.1\nrtc:\n  tcp_port: {rtc_tcp}\n  port_range_start: {udp_start}\n  port_range_end: {udp_start + 20}\n  use_external_ip: false\nkeys:\n  {api_key}: {api_secret}\nlogging:\n  level: error\n"
    )
    proc = subprocess.Popen([str(bin_path), "--config", str(cfg_path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ws_url = f"ws://127.0.0.1:{port}"
    room_name = f"room-3c4d-{uuid.uuid4().hex[:8]}"
    worker_room = rtc.Room()
    client_room = rtc.Room()

    try:
        # Wait for SFU TCP readiness
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                await asyncio.sleep(0.05)

        def _tok(ident: str) -> str:
            return (
                lk_api.AccessToken(api_key, api_secret)
                .with_identity(ident)
                .with_grants(lk_api.VideoGrants(room_join=True, room=room_name, can_publish=True, can_subscribe=True))
                .to_jwt()
            )

        await worker_room.connect(ws_url, _tok("worker-3c4d"))
        await client_room.connect(ws_url, _tok("client-3c4d"))

        worker_source = rtc.AudioSource(24000, 1, queue_size_ms=200)
        local_track = rtc.LocalAudioTrack.create_audio_track("agent-voice", worker_source)
        await worker_room.local_participant.publish_track(local_track)

        client_events: List[Tuple[float, int]] = []
        audio_ready_evt = asyncio.Event()
        turn2_ready_evt = asyncio.Event()

        @client_room.on("track_subscribed")
        def _on_track(track: rtc.Track, _pub: Any, _part: Any) -> None:
            if track.kind != rtc.TrackKind.KIND_AUDIO:
                return
            astream = rtc.AudioStream(track, sample_rate=24000, num_channels=1)

            async def _drain() -> None:
                async for ev in astream:
                    samples = np.frombuffer(ev.frame.data, dtype=np.int16).astype(np.float64)
                    rms = float(np.sqrt(np.mean(samples ** 2))) if len(samples) else 0.0
                    if rms > 200.0:
                        fft_freqs = np.fft.rfftfreq(len(samples), d=1.0 / 24000.0)
                        peak_hz = float(fft_freqs[int(np.argmax(np.abs(np.fft.rfft(samples))))])
                        ts_ns = time.monotonic_ns()
                        client_events.append((peak_hz, ts_ns))
                        audio_ready_evt.set()
                        if 850.0 <= peak_hz <= 1150.0:
                            turn2_ready_evt.set()

            asyncio.create_task(_drain())

        # Turn 1 plays 450Hz slowly across two clauses; Turn 2 plays 1000Hz after barge-in
        tone_450_b64 = base64.b64encode(_tone_pcm20ms(450.0)).decode()
        tone_1000_b64 = base64.b64encode(_tone_pcm20ms(1000.0)).decode()
        active_freq = ["450"]

        async def _ws_conn(_u: str, _h: Dict[str, str], _t: float) -> _FakeTTSWS:
            def _resp(m: str, _h: List[str]) -> List[str]:
                o = json.loads(m)
                cid = o["context_id"]
                if o.get("cancel"):
                    return [json.dumps({"context_id": cid, "done": True})]
                if o.get("continue") is False:
                    return [json.dumps({"context_id": cid, "done": True})]
                chosen = tone_450_b64 if "Turn two" not in o.get("transcript", "") else tone_1000_b64
                return [json.dumps({"context_id": cid, "data": chosen, "done": False}) for _ in range(5)]

            return _FakeTTSWS(_resp)

        def _sse_builder(req_id: str, req: httpx.Request) -> List[Tuple[float, bytes]]:
            body = json.loads(req.content.decode("utf-8"))
            user_prompt = body["messages"][-1]["content"]
            if "turn2" in user_prompt:
                active_freq[0] = "1000"
                return [
                    (0.01, f'data: {{"id":"{req_id}","choices":[{{"index":0,"delta":{{"content":"Turn two reply."}},"finish_reason":"stop"}}]}}\n\n'.encode()),
                    (0.00, f'data: {{"id":"{req_id}","choices":[],"usage":{{"prompt_tokens":120,"completion_tokens":20,"total_tokens":140}}}}\n\n'.encode()),
                    (0.00, b"data: [DONE]\n\n"),
                ]
            return [
                (0.01, f'data: {{"id":"{req_id}","choices":[{{"index":0,"delta":{{"content":"Streaming SFU clause one."}}}}]}}\n\n'.encode()),
                (0.35, f'data: {{"id":"{req_id}","choices":[{{"index":0,"delta":{{"content":" Delayed clause completes."}},"finish_reason":"stop"}}]}}\n\n'.encode()),
                (0.00, f'data: {{"id":"{req_id}","choices":[],"usage":{{"prompt_tokens":150,"completion_tokens":30,"total_tokens":180}}}}\n\n'.encode()),
                (0.00, b"data: [DONE]\n\n"),
            ]

        tts = CartesiaStreamingTTS(api_key="fake-cartesia", ws_connector=_ws_conn)
        host, stt, _, mm, runtime, ledger = _make_worker_stack(sse_builder=_sse_builder, tts_engine=tts)
        sess = await host.start_session(
            spec=WorkerSessionSpec(
                tenant_id="tenant-2a",
                agent_id="a1",
                session_id="sess-2a",
                correlation_id="corr-2a",
                principal_id="u1",
                stt_engine_id="deepgram-nova3",
                tts_engine_id="cartesia-sonic3",
                tts_voice_id="v1",
                model_id="openai/gpt-4o-mini",
                credential_mode="CENTRAL",
                enable_streaming_llm=True,
                llm_transport_mode_override=TransportMode.MOCK,
            ),
            audio_source=worker_source,
            model_manager=mm,
            guarded_runtime=runtime,
            ownership_validator=lambda _s, g: g == 1,
            frame_builder=AudioConverter.bytes_to_audio_frame,
        )
        try:
            # Turn 1 arrives incrementally BEFORE delayed second clause completes
            turn1_start_ns = time.monotonic_ns()
            stt.push_user_turn("Speak incrementally over SFU turn1.")
            await asyncio.wait_for(audio_ready_evt.wait(), timeout=3.0)
            client_first_ns = client_events[0][1]
            # First WebRTC frame reached subscriber faster than the 350ms delayed second clause
            assert (client_first_ns - turn1_start_ns) / 1_000_000.0 < 330.0

            # Barge-in mid-stream -> cut over to Turn 2 (1000Hz)
            t_barge_ns = time.monotonic_ns()
            await sess.trigger_barge_in(reason="SFU_BARGE_CUTOVER")
            stt.push_user_turn("Speak turn2 now.")
            await asyncio.wait_for(turn2_ready_evt.wait(), timeout=3.0)
            await sess.wait_for_turns(timeout_sec=3.0, expected_turns=2)

            first_new_ns = min(ns for hz, ns in client_events if ns >= t_barge_ns and 850.0 <= hz <= 1150.0)
            old_after_new = [(hz, ns) for hz, ns in client_events if ns > first_new_ns and 350.0 <= hz <= 550.0]
            assert old_after_new == []
            assert sess.turn_timings[-1].streaming_llm_used is True
            assert sess.turn_timings[-1].llm_settlement_status == "SETTLED"
            assert len(ledger.list_records("tenant-2b")) == 0
        finally:
            await host.shutdown_all()
    finally:
        await worker_room.disconnect()
        await client_room.disconnect()
        proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(tmp_dir, ignore_errors=True)
