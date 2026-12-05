"""
Cartesia Sonic Streaming TTS Adapter (Phase 3C.2).

Features:
- Genuine incremental WebSocket streaming (`wss://api.cartesia.ai/tts/websocket`)
  emitting validated 20ms PCM16 chunks via `PCM16FrameAccumulator` as packets arrive.
- Genuine upstream context cancellation via JSON `{"context_id": ..., "cancel": true}`.
- Deterministic WebSocket closure, strict timeout & backpressure handling, and TTFA/RTF tracking.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from typing import AsyncIterator, Dict, Optional

from src.voice_engine.contracts import (
    AudioEncoding,
    CancellationContext,
    EngineOperation,
    LicenseStatus,
    SpeechEngineCapabilities,
    SpeechEngineHealth,
    SpeechGenerationChunk,
    SpeechGenerationRequest,
    TransportMode,
    VoiceSessionContext,
)
from src.voice_engine.interfaces import (
    IncrementalTTSSession,
    SpeechBackpressureError,
    SpeechProviderFailureError,
    SpeechTimeoutError,
    SpeechUnauthorizedError,
    SpeechValidationError,
    StreamingTTSEngine,
)
from src.voice_engine.pcm_framing import PCM16FrameAccumulator
from src.voice_engine.provider_adapters import (
    ProviderWebSocketConnection,
    WebSocketConnector,
    default_websocket_connector,
    execute_guarded_ws_connect,
    normalize_provider_error,
    resolve_engine_transport_mode,
    resolve_provider_api_key,
    validate_pcm16_output_request,
)
from src.voice_engine.qualification_guardrails import (
    CARTESIA_DEFAULT_MAX_CHARS_PER_TURN,
    CartesiaSessionCreditTracker,
    CartesiaTurnReservation,
    GuardrailErrorCode,
    QualificationGuardrailError,
    ReservationOutcome,
    get_active_cartesia_tracker,
    get_active_live_permit,
)


class CartesiaStreamingTTS(StreamingTTSEngine):
    """Cartesia Sonic real-time streaming TTS implementing Nexus `StreamingTTSEngine`."""

    CARTESIA_WSS_ENDPOINT = "wss://api.cartesia.ai/tts/websocket"
    SUPPORTED_SAMPLE_RATES = (8000, 16000, 24000, 48000)

    def __init__(
        self,
        *,
        engine_id: str = "cartesia-sonic3",
        model_id: str = "sonic-3",
        api_version: str = "2024-06-10",
        native_sample_rate: int = 24000,
        api_key_env: str = "CARTESIA_API_KEY",
        api_key: Optional[str] = None,
        max_concurrent_streams: int = 8,
        connect_timeout_sec: float = 5.0,
        close_timeout_sec: float = 2.0,
        max_buffer_bytes: int = 262144,
        ws_connector: Optional[WebSocketConnector] = None,
        require_guardrail: bool = False,
        max_chars_per_turn: int = CARTESIA_DEFAULT_MAX_CHARS_PER_TURN,
        credit_tracker: Optional[CartesiaSessionCreditTracker] = None,
    ) -> None:
        if isinstance(max_chars_per_turn, bool) or not isinstance(max_chars_per_turn, int) or max_chars_per_turn <= 0:
            raise QualificationGuardrailError(
                GuardrailErrorCode.INVALID_BUDGET_CONFIG,
                f"max_chars_per_turn must be a positive integer (got {max_chars_per_turn!r}).",
            )
        self._engine_id = engine_id
        self.model_id = model_id
        self.api_version = api_version
        self.native_sample_rate = native_sample_rate
        self.api_key_env = api_key_env
        self._explicit_api_key = api_key
        self._max_concurrent_streams = max_concurrent_streams
        self._connect_timeout_sec = connect_timeout_sec
        self._close_timeout_sec = close_timeout_sec
        self._max_buffer_bytes = max_buffer_bytes
        self._ws_connector = ws_connector or default_websocket_connector
        self._require_guardrail = bool(require_guardrail)
        self._max_chars_per_turn = max_chars_per_turn
        self._credit_tracker = credit_tracker

        self._active_streams = 0
        self._open_sockets: set[ProviderWebSocketConnection] = set()
        self._last_ttfa_ms: Optional[float] = None
        self._last_error_code: Optional[str] = None

    def _resolve_session_tracker(
        self,
        session: VoiceSessionContext,
    ) -> Optional[CartesiaSessionCreditTracker]:
        tracker = get_active_cartesia_tracker()
        if tracker is not None:
            if tracker.tenant_id == session.tenant_id and tracker.session_id == session.session_id:
                return tracker
        if self._credit_tracker is not None:
            if (
                self._credit_tracker.tenant_id == session.tenant_id
                and self._credit_tracker.session_id == session.session_id
            ):
                return self._credit_tracker
        permit = get_active_live_permit()
        if permit is not None and permit.controller is not None:
            ctrl_tracker = permit.controller.get_cartesia_session_budget(
                tenant_id=session.tenant_id,
                session_id=session.session_id,
            )
            if ctrl_tracker is not None:
                return ctrl_tracker
        return self._credit_tracker

    def _effective_max_chars_per_turn(
        self,
        tracker: Optional[CartesiaSessionCreditTracker],
    ) -> int:
        if tracker is not None:
            return min(self._max_chars_per_turn, tracker.config.max_chars_per_turn)
        return self._max_chars_per_turn

    @property
    def transport_mode(self) -> TransportMode:
        return resolve_engine_transport_mode(self)

    def capabilities(self) -> SpeechEngineCapabilities:
        return SpeechEngineCapabilities(
            engine_id=self._engine_id,
            provider_name=f"cartesia:{self.model_id}",
            is_mock=False,
            supported_operations=(EngineOperation.STREAMING_TTS,),
            native_sample_rate=self.native_sample_rate,
            supported_sample_rates=self.SUPPORTED_SAMPLE_RATES,
            supported_channels=(1,),
            supported_encodings=(AudioEncoding.PCM_S16LE,),
            supports_true_token_streaming=True,
            supports_mid_stream_cancel=True,
            max_concurrent_streams=self._max_concurrent_streams,
            license_status=LicenseStatus.CLEARED_FOR_COMMERCIAL_REVIEW,
        )

    async def health(self) -> SpeechEngineHealth:
        return SpeechEngineHealth(
            engine_id=self._engine_id,
            healthy=self._last_error_code is None,
            degraded=self._active_streams >= self._max_concurrent_streams,
            active_streams=self._active_streams,
            max_concurrent_streams=self._max_concurrent_streams,
            last_ttfa_ms=self._last_ttfa_ms,
            last_error_code=self._last_error_code,
            license_cleared_for_env=False,
        )

    def build_ws_url(self) -> str:
        return f"{self.CARTESIA_WSS_ENDPOINT}?cartesia_version={self.api_version}"

    def build_ws_headers(self, api_key: str) -> Dict[str, str]:
        return {
            "X-API-Key": api_key,
            "Cartesia-Version": self.api_version,
        }

    def build_payload(self, request: SpeechGenerationRequest, context_id: str) -> Dict[str, object]:
        return {
            "context_id": context_id,
            "model_id": self.model_id,
            "transcript": request.text,
            "language": request.language,
            "voice": {"mode": "id", "id": request.voice_id},
            "output_format": {
                "container": "raw",
                "encoding": request.target_encoding.value,
                "sample_rate": request.target_sample_rate,
            },
        }

    async def _send_upstream_cancel(
        self,
        ws: ProviderWebSocketConnection,
        context_id: str,
    ) -> None:
        if ws.is_open:
            try:
                await asyncio.wait_for(
                    ws.send_text(json.dumps({"context_id": context_id, "cancel": True})),
                    timeout=self._close_timeout_sec,
                )
            except Exception:
                pass

    async def synthesize_stream(
        self,
        request: SpeechGenerationRequest,
        session: VoiceSessionContext,
        cancellation: CancellationContext,
    ) -> AsyncIterator[SpeechGenerationChunk]:
        validate_pcm16_output_request(
            sample_rate=request.target_sample_rate,
            channels=request.target_channels,
            encoding=request.target_encoding,
            supported_sample_rates=self.SUPPORTED_SAMPLE_RATES,
            provider_name="cartesia",
        )
        if self._active_streams >= self._max_concurrent_streams:
            raise SpeechBackpressureError(
                f"Cartesia concurrency saturated ({self._max_concurrent_streams})."
            )

        # --- Per-turn and session char enforcement BEFORE WebSocket connect ---
        submitted_text = request.text or ""
        submitted_len = len(submitted_text)
        eff_max_chars = self._effective_max_chars_per_turn(self._resolve_session_tracker(session))
        if submitted_len > eff_max_chars:
            raise QualificationGuardrailError(
                GuardrailErrorCode.TTS_TURN_CHAR_LIMIT_EXCEEDED,
                f"synthesize_stream: submitted text length ({submitted_len}) exceeds per-turn "
                f"Cartesia char cap ({eff_max_chars}).",
            )
        tracker = self._resolve_session_tracker(session)
        tts_turn_res: Optional[CartesiaTurnReservation] = None
        if tracker is not None:
            tts_turn_res = tracker.reserve_turn(
                transport_mode=self.transport_mode,
                initial_chars=submitted_len,
            )

        api_key = resolve_provider_api_key(
            explicit_key=self._explicit_api_key,
            env_var=self.api_key_env,
            provider_name="cartesia",
        )

        url = self.build_ws_url()
        headers = self.build_ws_headers(api_key)
        try:
            ws, _ = await asyncio.wait_for(
                execute_guarded_ws_connect(
                    connector=self._ws_connector,
                    provider_name="cartesia",
                    operation="tts_stream",
                    tenant_id=session.tenant_id,
                    url=url,
                    headers=headers,
                    timeout_sec=self._connect_timeout_sec,
                    require_guardrail=self._require_guardrail,
                    transport_mode=self.transport_mode,
                ),
                timeout=self._connect_timeout_sec,
            )
        except (QualificationGuardrailError, SpeechUnauthorizedError, SpeechValidationError, SpeechBackpressureError):
            raise
        except asyncio.TimeoutError as exc:
            self._last_error_code = "CARTESIA_CONNECT_TIMEOUT"
            raise SpeechTimeoutError("Cartesia WebSocket connect timed out.") from exc
        except Exception as exc:
            self._last_error_code = type(exc).__name__
            raise normalize_provider_error("cartesia", exc) from exc

        self._active_streams += 1
        self._open_sockets.add(ws)
        context_id = f"{request.utterance_id}-{uuid.uuid4().hex[:8]}"
        start_ns = time.monotonic_ns()
        deadline_sec = request.timeout_ms / 1000.0
        accumulator = PCM16FrameAccumulator(
            sample_rate=request.target_sample_rate,
            frame_duration_ms=20,
            max_buffer_bytes=self._max_buffer_bytes,
        )
        sequence = 0
        total_pcm_bytes = 0
        ttfa_ms: Optional[float] = None
        cancel_sent = False
        _stream_succeeded = False

        try:
            await ws.send_text(json.dumps(self.build_payload(request, context_id)))
            while True:
                if cancellation.is_cancelled:
                    await self._send_upstream_cancel(ws, context_id)
                    cancel_sent = True
                    cancellation.mark_completed()
                    break

                elapsed_sec = (time.monotonic_ns() - start_ns) / 1_000_000_000.0
                remaining = deadline_sec - elapsed_sec
                if remaining <= 0:
                    await self._send_upstream_cancel(ws, context_id)
                    self._last_error_code = "CARTESIA_TIMEOUT"
                    raise SpeechTimeoutError(f"Cartesia stream exceeded {request.timeout_ms}ms timeout.")

                recv_task = asyncio.create_task(ws.recv())
                cancel_task = asyncio.create_task(cancellation.wait_cancelled())
                done_tasks, pending_tasks = await asyncio.wait(
                    {recv_task, cancel_task},
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending_tasks:
                    p.cancel()
                    try:
                        await p
                    except (asyncio.CancelledError, Exception):
                        pass

                if not done_tasks:
                    await self._send_upstream_cancel(ws, context_id)
                    self._last_error_code = "CARTESIA_TIMEOUT"
                    raise SpeechTimeoutError(f"Cartesia stream timed out after {request.timeout_ms}ms.")

                if cancellation.is_cancelled or cancel_task in done_tasks:
                    await self._send_upstream_cancel(ws, context_id)
                    cancel_sent = True
                    cancellation.mark_completed()
                    break

                msg = recv_task.result()
                if msg is None:
                    raise SpeechProviderFailureError("Cartesia WebSocket closed unexpectedly before done.")

                raw_pcm = b""
                stream_done = False
                if isinstance(msg, bytes):
                    raw_pcm = msg
                elif isinstance(msg, str):
                    data = json.loads(msg)
                    if data.get("context_id") and data.get("context_id") != context_id:
                        continue
                    if data.get("error"):
                        self._last_error_code = "CARTESIA_UPSTREAM_ERROR"
                        raise SpeechProviderFailureError(f"Cartesia error: {data.get('error')}")
                    if data.get("data"):
                        raw_pcm = base64.b64decode(data["data"])
                    stream_done = bool(data.get("done", False))

                if raw_pcm:
                    try:
                        frames = accumulator.push(raw_pcm)
                    except (ValueError, BufferError) as exc:
                        raise SpeechProviderFailureError(f"Cartesia invalid PCM chunk: {exc}") from exc
                    for frame_bytes in frames:
                        if cancellation.is_cancelled:
                            await self._send_upstream_cancel(ws, context_id)
                            cancel_sent = True
                            break
                        if ttfa_ms is None:
                            ttfa_ms = (time.monotonic_ns() - start_ns) / 1_000_000.0
                            self._last_ttfa_ms = ttfa_ms
                        total_pcm_bytes += len(frame_bytes)
                        yield SpeechGenerationChunk(
                            tenant_id=request.tenant_id,
                            session_id=request.session_id,
                            correlation_id=request.correlation_id,
                            utterance_id=request.utterance_id,
                            engine_id=self._engine_id,
                            sequence=sequence,
                            timestamp_ns=time.time_ns(),
                            audio_bytes=frame_bytes,
                            sample_rate=request.target_sample_rate,
                            channels=1,
                            encoding=AudioEncoding.PCM_S16LE,
                            frame_duration_ms=20,
                            is_final=False,
                            ttfa_ms=ttfa_ms if sequence == 0 else None,
                        )
                        sequence += 1

                if cancel_sent:
                    cancellation.mark_completed()
                    break

                if stream_done:
                    tail_frames = accumulator.flush_final_padded()
                    proc_ms = (time.monotonic_ns() - start_ns) / 1_000_000.0
                    audio_dur_ms = max(0.001, (total_pcm_bytes / (2 * request.target_sample_rate)) * 1000.0)
                    rtf = proc_ms / audio_dur_ms
                    if tail_frames:
                        frame_bytes = tail_frames[0]
                        if ttfa_ms is None:
                            ttfa_ms = proc_ms
                            self._last_ttfa_ms = ttfa_ms
                        yield SpeechGenerationChunk(
                            tenant_id=request.tenant_id,
                            session_id=request.session_id,
                            correlation_id=request.correlation_id,
                            utterance_id=request.utterance_id,
                            engine_id=self._engine_id,
                            sequence=sequence,
                            timestamp_ns=time.time_ns(),
                            audio_bytes=frame_bytes,
                            sample_rate=request.target_sample_rate,
                            channels=1,
                            encoding=AudioEncoding.PCM_S16LE,
                            frame_duration_ms=20,
                            is_final=True,
                            ttfa_ms=ttfa_ms if sequence == 0 else None,
                            processing_time_ms=proc_ms,
                            rtf=rtf,
                        )
                    else:
                        frame_bytes = b"\x00" * accumulator.frame_bytes
                        yield SpeechGenerationChunk(
                            tenant_id=request.tenant_id,
                            session_id=request.session_id,
                            correlation_id=request.correlation_id,
                            utterance_id=request.utterance_id,
                            engine_id=self._engine_id,
                            sequence=sequence,
                            timestamp_ns=time.time_ns(),
                            audio_bytes=frame_bytes,
                            sample_rate=request.target_sample_rate,
                            channels=1,
                            encoding=AudioEncoding.PCM_S16LE,
                            frame_duration_ms=20,
                            is_final=True,
                            processing_time_ms=proc_ms,
                            rtf=rtf,
                        )
                    self._last_error_code = None
                    break
        except (SpeechTimeoutError, SpeechProviderFailureError, SpeechBackpressureError):
            raise
        except asyncio.CancelledError:
            await self._send_upstream_cancel(ws, context_id)
            raise
        except Exception as exc:
            self._last_error_code = type(exc).__name__
            raise normalize_provider_error("cartesia", exc) from exc
        finally:
            accumulator.clear()
            if tts_turn_res is not None and tracker is not None:
                try:
                    tracker.finalize_turn(
                        turn_id=tts_turn_res.turn_id,
                        outcome=ReservationOutcome.CANCELLED if cancel_sent else ReservationOutcome.AMBIGUOUS,
                    )
                except Exception:
                    pass
            self._active_streams = max(0, self._active_streams - 1)
            self._open_sockets.discard(ws)
            try:
                await asyncio.wait_for(ws.close(), timeout=self._close_timeout_sec)
            except Exception:
                pass

    async def close(self) -> None:
        sockets = list(self._open_sockets)
        self._open_sockets.clear()
        for ws in sockets:
            try:
                await asyncio.wait_for(ws.close(), timeout=self._close_timeout_sec)
            except Exception:
                pass

    async def open_incremental_session(
        self,
        request: SpeechGenerationRequest,
        session: VoiceSessionContext,
        cancellation: CancellationContext,
    ) -> "CartesiaIncrementalTTSSession":
        """
        Opens a single shared Cartesia WebSocket `context_id` session for incremental clause
        pushes (`continue: true` -> `continue: false`), preserving upstream `cancel: true`.
        Verified offline via injected WebSocket tests pending live provider qualification.
        """
        validate_pcm16_output_request(
            sample_rate=request.target_sample_rate,
            channels=request.target_channels,
            encoding=request.target_encoding,
            supported_sample_rates=self.SUPPORTED_SAMPLE_RATES,
            provider_name="cartesia",
        )
        if self._active_streams >= self._max_concurrent_streams:
            raise SpeechBackpressureError(
                f"Cartesia concurrency saturated ({self._max_concurrent_streams})."
            )
        api_key = resolve_provider_api_key(
            explicit_key=self._explicit_api_key,
            env_var=self.api_key_env,
            provider_name="cartesia",
        )
        url = self.build_ws_url()
        headers = self.build_ws_headers(api_key)
        try:
            ws, _ = await asyncio.wait_for(
                execute_guarded_ws_connect(
                    connector=self._ws_connector,
                    provider_name="cartesia",
                    operation="tts_incremental_session",
                    tenant_id=session.tenant_id,
                    url=url,
                    headers=headers,
                    timeout_sec=self._connect_timeout_sec,
                    require_guardrail=self._require_guardrail,
                    transport_mode=self.transport_mode,
                ),
                timeout=self._connect_timeout_sec,
            )
        except (QualificationGuardrailError, SpeechUnauthorizedError, SpeechValidationError, SpeechBackpressureError):
            raise
        except asyncio.TimeoutError as exc:
            self._last_error_code = "CARTESIA_CONNECT_TIMEOUT"
            raise SpeechTimeoutError("Cartesia WebSocket connect timed out.") from exc
        except Exception as exc:
            self._last_error_code = type(exc).__name__
            raise normalize_provider_error("cartesia", exc) from exc

        self._active_streams += 1
        self._open_sockets.add(ws)
        context_id = f"{request.utterance_id}-{uuid.uuid4().hex[:8]}"
        tts_session_tracker = self._resolve_session_tracker(session)
        tts_session_turn_res: Optional[CartesiaTurnReservation] = None
        if tts_session_tracker is not None:
            tts_session_turn_res = tts_session_tracker.reserve_turn(
                transport_mode=self.transport_mode,
                initial_chars=0,
            )
        return CartesiaIncrementalTTSSession(
            adapter=self,
            ws=ws,
            request=request,
            cancellation=cancellation,
            context_id=context_id,
            credit_tracker=tts_session_tracker,
            turn_reservation=tts_session_turn_res,
        )


class CartesiaIncrementalTTSSession(IncrementalTTSSession):
    """Single-connection Cartesia clause streaming session (`continue: true` / `cancel: true`)."""

    def __init__(
        self,
        *,
        adapter: CartesiaStreamingTTS,
        ws: ProviderWebSocketConnection,
        request: SpeechGenerationRequest,
        cancellation: CancellationContext,
        context_id: str,
        credit_tracker: Optional[CartesiaSessionCreditTracker] = None,
        turn_reservation: Optional[CartesiaTurnReservation] = None,
    ) -> None:
        self._adapter = adapter
        self._ws = ws
        self._request = request
        self._cancellation = cancellation
        self._context_id = context_id
        self._send_lock = asyncio.Lock()
        self._input_ended = False
        self._cancelled = False
        self._closed = False
        self._start_ns = time.monotonic_ns()
        self._clauses_sent = 0
        self._credit_tracker = credit_tracker
        self._turn_reservation = turn_reservation

    async def send_text(self, text_chunk: str) -> None:
        clean = (text_chunk or "").strip()
        if not clean:
            return
        submitted_text = clean + " "
        submitted_len = len(submitted_text)
        async with self._send_lock:
            if self._cancelled or self._closed or self._input_ended or not self._ws.is_open:
                return
            # Enforce per-turn and per-session char caps BEFORE send, under _send_lock
            if self._credit_tracker is not None and self._turn_reservation is not None:
                self._credit_tracker.consume_chars(
                    turn_id=self._turn_reservation.turn_id,
                    char_count=submitted_len,
                    transport_mode=self._adapter.transport_mode,
                )
            elif submitted_len > self._adapter._max_chars_per_turn:
                raise QualificationGuardrailError(
                    GuardrailErrorCode.TTS_TURN_CHAR_LIMIT_EXCEEDED,
                    f"send_text: submitted text length ({submitted_len}) exceeds per-turn "
                    f"Cartesia char cap ({self._adapter._max_chars_per_turn}).",
                )
            payload = {
                "context_id": self._context_id,
                "model_id": self._adapter.model_id,
                "transcript": submitted_text,
                "language": self._request.language,
                "voice": {"mode": "id", "id": self._request.voice_id},
                "output_format": {
                    "container": "raw",
                    "encoding": self._request.target_encoding.value,
                    "sample_rate": self._request.target_sample_rate,
                },
                "continue": True,
            }
            await self._ws.send_text(json.dumps(payload))
            self._clauses_sent += 1

    async def end_input(self) -> None:
        async with self._send_lock:
            if self._cancelled or self._closed or self._input_ended:
                return
            self._input_ended = True
            if self._ws.is_open:
                payload = {
                    "context_id": self._context_id,
                    "model_id": self._adapter.model_id,
                    "transcript": "",
                    "language": self._request.language,
                    "voice": {"mode": "id", "id": self._request.voice_id},
                    "output_format": {
                        "container": "raw",
                        "encoding": self._request.target_encoding.value,
                        "sample_rate": self._request.target_sample_rate,
                    },
                    "continue": False,
                }
                await self._ws.send_text(json.dumps(payload))

    async def cancel(self, reason: str = "cancelled") -> None:
        async with self._send_lock:
            if self._cancelled:
                return
            self._cancelled = True
            await self._adapter._send_upstream_cancel(self._ws, self._context_id)

    async def receive_chunks(self) -> AsyncIterator[SpeechGenerationChunk]:
        accumulator = PCM16FrameAccumulator(
            sample_rate=self._request.target_sample_rate,
            frame_duration_ms=20,
            max_buffer_bytes=self._adapter._max_buffer_bytes,
        )
        deadline_sec = self._request.timeout_ms / 1000.0
        sequence = 0
        total_pcm_bytes = 0
        ttfa_ms: Optional[float] = None

        try:
            while True:
                if self._cancellation.is_cancelled or self._cancelled:
                    await self.cancel()
                    self._cancellation.mark_completed()
                    break

                elapsed_sec = (time.monotonic_ns() - self._start_ns) / 1_000_000_000.0
                remaining = deadline_sec - elapsed_sec
                if remaining <= 0:
                    await self.cancel("timeout")
                    self._adapter._last_error_code = "CARTESIA_TIMEOUT"
                    raise SpeechTimeoutError(f"Cartesia stream exceeded {self._request.timeout_ms}ms timeout.")

                recv_task = asyncio.create_task(self._ws.recv())
                cancel_task = asyncio.create_task(self._cancellation.wait_cancelled())
                done_tasks, pending_tasks = await asyncio.wait(
                    {recv_task, cancel_task},
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending_tasks:
                    p.cancel()
                    try:
                        await p
                    except (asyncio.CancelledError, Exception):
                        pass

                if not done_tasks:
                    await self.cancel("timeout")
                    self._adapter._last_error_code = "CARTESIA_TIMEOUT"
                    raise SpeechTimeoutError(f"Cartesia stream timed out after {self._request.timeout_ms}ms.")

                if self._cancellation.is_cancelled or cancel_task in done_tasks:
                    await self.cancel()
                    self._cancellation.mark_completed()
                    break

                msg = recv_task.result()
                if msg is None:
                    if self._input_ended and self._clauses_sent == 0:
                        break
                    raise SpeechProviderFailureError("Cartesia WebSocket closed unexpectedly before done.")

                raw_pcm = b""
                stream_done = False
                if isinstance(msg, bytes):
                    raw_pcm = msg
                elif isinstance(msg, str):
                    data = json.loads(msg)
                    if data.get("context_id") and data.get("context_id") != self._context_id:
                        continue
                    if data.get("error"):
                        self._adapter._last_error_code = "CARTESIA_UPSTREAM_ERROR"
                        raise SpeechProviderFailureError(f"Cartesia error: {data.get('error')}")
                    if data.get("data"):
                        raw_pcm = base64.b64decode(data["data"])
                    stream_done = bool(data.get("done", False))

                if raw_pcm:
                    try:
                        frames = accumulator.push(raw_pcm)
                    except (ValueError, BufferError) as exc:
                        raise SpeechProviderFailureError(f"Cartesia invalid PCM chunk: {exc}") from exc
                    for frame_bytes in frames:
                        if self._cancellation.is_cancelled or self._cancelled:
                            await self.cancel()
                            self._cancellation.mark_completed()
                            return
                        if ttfa_ms is None:
                            ttfa_ms = (time.monotonic_ns() - self._start_ns) / 1_000_000.0
                            self._adapter._last_ttfa_ms = ttfa_ms
                        total_pcm_bytes += len(frame_bytes)
                        yield SpeechGenerationChunk(
                            tenant_id=self._request.tenant_id,
                            session_id=self._request.session_id,
                            correlation_id=self._request.correlation_id,
                            utterance_id=self._request.utterance_id,
                            engine_id=self._adapter._engine_id,
                            sequence=sequence,
                            timestamp_ns=time.time_ns(),
                            audio_bytes=frame_bytes,
                            sample_rate=self._request.target_sample_rate,
                            channels=1,
                            encoding=AudioEncoding.PCM_S16LE,
                            frame_duration_ms=20,
                            is_final=False,
                            ttfa_ms=ttfa_ms if sequence == 0 else None,
                        )
                        sequence += 1

                if stream_done:
                    tail_frames = accumulator.flush_final_padded()
                    proc_ms = (time.monotonic_ns() - self._start_ns) / 1_000_000.0
                    audio_dur_ms = max(0.001, (total_pcm_bytes / (2 * self._request.target_sample_rate)) * 1000.0)
                    rtf = proc_ms / audio_dur_ms
                    final_bytes = tail_frames[0] if tail_frames else (b"\x00" * accumulator.frame_bytes)
                    if ttfa_ms is None:
                        ttfa_ms = proc_ms
                        self._adapter._last_ttfa_ms = ttfa_ms
                    yield SpeechGenerationChunk(
                        tenant_id=self._request.tenant_id,
                        session_id=self._request.session_id,
                        correlation_id=self._request.correlation_id,
                        utterance_id=self._request.utterance_id,
                        engine_id=self._adapter._engine_id,
                        sequence=sequence,
                        timestamp_ns=time.time_ns(),
                        audio_bytes=final_bytes,
                        sample_rate=self._request.target_sample_rate,
                        channels=1,
                        encoding=AudioEncoding.PCM_S16LE,
                        frame_duration_ms=20,
                        is_final=True,
                        ttfa_ms=ttfa_ms if sequence == 0 else None,
                        processing_time_ms=proc_ms,
                        rtf=rtf,
                    )
                    self._adapter._last_error_code = None
                    break
        except (SpeechTimeoutError, SpeechProviderFailureError, SpeechBackpressureError):
            raise
        except asyncio.CancelledError:
            await self.cancel("task_cancelled")
            raise
        except Exception as exc:
            self._adapter._last_error_code = type(exc).__name__
            raise normalize_provider_error("cartesia", exc) from exc
        finally:
            accumulator.clear()
            await self.close()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._adapter._active_streams = max(0, self._adapter._active_streams - 1)
        self._adapter._open_sockets.discard(self._ws)
        try:
            await asyncio.wait_for(self._ws.close(), timeout=self._adapter._close_timeout_sec)
        except Exception:
            pass
