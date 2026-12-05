"""
Deepgram Streaming Speech-to-Text Adapter (Phase 3C.2).

Connects to Deepgram `/v1/listen` WebSocket (`linear16`, interim results, endpointing)
or an injected `WebSocketConnector` for isolated testing without paid API calls.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import AsyncIterator, Dict, Optional
from urllib.parse import urlencode

from src.voice_engine.contracts import (
    AudioEncoding,
    AudioInputFrame,
    CancellationContext,
    EngineOperation,
    LicenseStatus,
    SpeechEngineCapabilities,
    SpeechEngineHealth,
    SpeechRecognitionResult,
    TransportMode,
    VoiceSessionContext,
)
from src.voice_engine.interfaces import (
    SpeechBackpressureError,
    SpeechProviderFailureError,
    SpeechTimeoutError,
    SpeechUnauthorizedError,
    SpeechValidationError,
    StreamingSTTEngine,
)
from src.voice_engine.observability import redact_transcript_for_telemetry
from src.voice_engine.provider_adapters import (
    ProviderWebSocketConnection,
    WebSocketConnector,
    default_websocket_connector,
    execute_guarded_ws_connect,
    normalize_provider_error,
    resolve_engine_transport_mode,
    resolve_provider_api_key,
)
from src.voice_engine.qualification_guardrails import QualificationGuardrailError


class DeepgramStreamingSTT(StreamingSTTEngine):
    """Real-time Deepgram WebSocket STT implementing Nexus `StreamingSTTEngine`."""

    DEEPGRAM_WSS_ENDPOINT = "wss://api.deepgram.com/v1/listen"
    SUPPORTED_SAMPLE_RATES = (8000, 16000, 24000, 48000)

    def __init__(
        self,
        *,
        engine_id: str = "deepgram-nova3",
        model: str = "nova-3",
        language: str = "en-US",
        punctuate: bool = True,
        endpointing_ms: int = 300,
        utterance_end_ms: Optional[int] = None,
        sample_rate: int = 16000,
        api_key_env: str = "DEEPGRAM_API_KEY",
        api_key: Optional[str] = None,
        max_queue_size: int = 128,
        max_concurrent_streams: int = 8,
        connect_timeout_sec: float = 5.0,
        close_timeout_sec: float = 2.0,
        ws_connector: Optional[WebSocketConnector] = None,
        require_guardrail: bool = False,
    ) -> None:
        if sample_rate not in self.SUPPORTED_SAMPLE_RATES:
            raise SpeechValidationError(
                f"Deepgram sample_rate={sample_rate} unsupported; expected {self.SUPPORTED_SAMPLE_RATES}."
            )
        self._engine_id = engine_id
        self.model = model
        self.language = language
        self.punctuate = punctuate
        self.endpointing_ms = endpointing_ms
        self.utterance_end_ms = utterance_end_ms
        self.sample_rate = sample_rate
        self.api_key_env = api_key_env
        self._explicit_api_key = api_key
        self._max_queue_size = max_queue_size
        self._max_concurrent_streams = max_concurrent_streams
        self._connect_timeout_sec = connect_timeout_sec
        self._close_timeout_sec = close_timeout_sec
        self._ws_connector = ws_connector or default_websocket_connector
        self._require_guardrail = bool(require_guardrail)

        self._sessions: Dict[str, _DeepgramSessionState] = {}
        self._last_error_code: Optional[str] = None

    @property
    def transport_mode(self) -> TransportMode:
        return resolve_engine_transport_mode(self)

    def capabilities(self) -> SpeechEngineCapabilities:
        return SpeechEngineCapabilities(
            engine_id=self._engine_id,
            provider_name=f"deepgram:{self.model}",
            is_mock=False,
            supported_operations=(EngineOperation.STREAMING_STT,),
            native_sample_rate=self.sample_rate,
            supported_sample_rates=self.SUPPORTED_SAMPLE_RATES,
            supported_channels=(1,),
            supported_encodings=(AudioEncoding.PCM_S16LE,),
            supports_true_token_streaming=True,
            supports_mid_stream_cancel=True,
            max_concurrent_streams=self._max_concurrent_streams,
            license_status=LicenseStatus.CLEARED_FOR_COMMERCIAL_REVIEW,
        )

    async def health(self) -> SpeechEngineHealth:
        active = len(self._sessions)
        return SpeechEngineHealth(
            engine_id=self._engine_id,
            healthy=self._last_error_code is None,
            degraded=active >= self._max_concurrent_streams,
            active_streams=active,
            max_concurrent_streams=self._max_concurrent_streams,
            queue_depth=sum(s.queue.qsize() for s in self._sessions.values()),
            last_error_code=self._last_error_code,
            license_cleared_for_env=False,
        )

    def build_connection_url(self, *, sample_rate: Optional[int] = None) -> str:
        rate = sample_rate or self.sample_rate
        params = {
            "model": self.model,
            "language": self.language,
            "punctuate": str(self.punctuate).lower(),
            "interim_results": "true",
            "encoding": "linear16",
            "channels": "1",
            "sample_rate": str(rate),
            "endpointing": str(self.endpointing_ms),
            "vad_events": "true",
        }
        if self.utterance_end_ms is not None:
            params["utterance_end_ms"] = str(self.utterance_end_ms)
        if "flux" in self.model.lower():
            params["conversational"] = "true"
        return f"{self.DEEPGRAM_WSS_ENDPOINT}?{urlencode(params)}"

    async def open_stream(
        self,
        session: VoiceSessionContext,
        cancellation: CancellationContext,
    ) -> None:
        if len(self._sessions) >= self._max_concurrent_streams:
            raise SpeechBackpressureError(
                f"Deepgram active streams saturated ({self._max_concurrent_streams})."
            )
        if session.sample_rate not in self.SUPPORTED_SAMPLE_RATES:
            raise SpeechValidationError(
                f"Session sample_rate={session.sample_rate} unsupported by Deepgram."
            )
        api_key = resolve_provider_api_key(
            explicit_key=self._explicit_api_key,
            env_var=self.api_key_env,
            provider_name="deepgram",
        )
        url = self.build_connection_url(sample_rate=session.sample_rate)
        headers = {"Authorization": f"Token {api_key}"}

        try:
            ws, _ = await asyncio.wait_for(
                execute_guarded_ws_connect(
                    connector=self._ws_connector,
                    provider_name="deepgram",
                    operation="stt_session",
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
            self._last_error_code = "DEEPGRAM_CONNECT_TIMEOUT"
            raise SpeechTimeoutError("Deepgram WebSocket connect timed out.") from exc
        except Exception as exc:
            self._last_error_code = type(exc).__name__
            raise normalize_provider_error("deepgram", exc) from exc

        state = _DeepgramSessionState(
            session=session,
            ws=ws,
            cancellation=cancellation,
            queue=asyncio.Queue(maxsize=self._max_queue_size),
            started_ns=time.monotonic_ns(),
        )
        state.recv_task = asyncio.create_task(self._receive_loop(state))
        self._sessions[session.session_id] = state
        self._last_error_code = None

    async def push_frame(self, frame: AudioInputFrame, cancellation: CancellationContext) -> None:
        if cancellation.is_cancelled:
            return
        state = self._sessions.get(frame.session_id)
        if state is None or state.closed:
            raise SpeechProviderFailureError("Deepgram stream is closed or uninitialized.")
        if frame.tenant_id != state.session.tenant_id:
            raise SpeechProviderFailureError("Deepgram frame tenant_id mismatch.")
        if frame.encoding != AudioEncoding.PCM_S16LE:
            raise SpeechValidationError("Deepgram adapter requires normalized PCM_S16LE frames.")
        if frame.sample_rate != state.session.sample_rate:
            raise SpeechValidationError(
                f"Frame rate {frame.sample_rate} does not match stream rate {state.session.sample_rate}."
            )
        try:
            state.last_push_ns = time.monotonic_ns()
            await state.ws.send_bytes(frame.data)
        except Exception as exc:
            self._last_error_code = type(exc).__name__
            await self.close_stream(state.session)
            raise normalize_provider_error("deepgram", exc) from exc

    async def _receive_loop(self, state: _DeepgramSessionState) -> None:
        try:
            while not state.closed and not state.cancellation.is_cancelled and state.ws.is_open:
                raw = await state.ws.recv()
                if state.closed or state.cancellation.is_cancelled:
                    break
                if raw is None:
                    break
                if not isinstance(raw, str):
                    continue
                data = json.loads(raw)
                msg_type = data.get("type", "")
                if msg_type == "Error":
                    state.error = SpeechProviderFailureError(
                        f"Deepgram upstream error: {data.get('err_code') or 'UNKNOWN'}"
                    )
                    break

                transcript = ""
                confidence = 0.0
                is_final = bool(data.get("is_final", False))
                end_of_turn = bool(data.get("speech_final", False))

                if msg_type == "UtteranceEnd":
                    end_of_turn = True
                    is_final = True
                else:
                    alts = data.get("channel", {}).get("alternatives", [])
                    if alts:
                        alt = alts[0]
                        transcript = str(alt.get("transcript", ""))
                        confidence = max(0.0, min(1.0, float(alt.get("confidence", 0.0))))

                if not transcript and msg_type != "UtteranceEnd":
                    continue

                if state.cancellation.is_cancelled or state.closed:
                    break

                redacted_text, _, _ = redact_transcript_for_telemetry(transcript)
                ref_ns = state.last_push_ns or state.started_ns
                latency_ms = max(0.0, (time.monotonic_ns() - ref_ns) / 1_000_000.0)
                result = SpeechRecognitionResult(
                    tenant_id=state.session.tenant_id,
                    session_id=state.session.session_id,
                    correlation_id=state.session.correlation_id,
                    engine_id=self._engine_id,
                    sequence=state.next_sequence,
                    timestamp_ns=time.time_ns(),
                    text=redacted_text,
                    is_final=is_final,
                    end_of_turn=end_of_turn,
                    confidence=confidence,
                    processing_latency_ms=latency_ms,
                )
                state.next_sequence += 1

                if state.queue.full():
                    state.error = SpeechBackpressureError("Deepgram transcript queue saturated.")
                    break
                state.queue.put_nowait(result)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            if not state.closed and not state.cancellation.is_cancelled:
                state.error = normalize_provider_error("deepgram", exc)
        finally:
            state.eof = True

    async def stream_results(
        self,
        session: VoiceSessionContext,
        cancellation: CancellationContext,
    ) -> AsyncIterator[SpeechRecognitionResult]:
        state = self._sessions.get(session.session_id)
        if state is None:
            raise SpeechProviderFailureError("Deepgram stream not opened for session.")

        while not state.closed and not cancellation.is_cancelled:
            if state.error is not None:
                err = state.error
                await self.close_stream(session)
                raise err
            if state.eof and state.queue.empty():
                break
            try:
                item = await asyncio.wait_for(state.queue.get(), timeout=0.05)
                if cancellation.is_cancelled or state.closed:
                    break
                yield item
            except asyncio.TimeoutError:
                continue

        if cancellation.is_cancelled:
            await self.close_stream(session)

    async def close_stream(self, session: VoiceSessionContext) -> None:
        state = self._sessions.pop(session.session_id, None)
        if state is None or state.closed:
            return
        state.closed = True
        if state.recv_task and not state.recv_task.done():
            state.recv_task.cancel()
            try:
                await asyncio.wait_for(state.recv_task, timeout=self._close_timeout_sec)
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                pass
        if state.ws.is_open:
            try:
                await asyncio.wait_for(
                    state.ws.send_text(json.dumps({"type": "CloseStream"})),
                    timeout=self._close_timeout_sec,
                )
            except Exception:
                pass
            try:
                await asyncio.wait_for(state.ws.close(), timeout=self._close_timeout_sec)
            except Exception:
                pass


class _DeepgramSessionState:
    def __init__(
        self,
        *,
        session: VoiceSessionContext,
        ws: ProviderWebSocketConnection,
        cancellation: CancellationContext,
        queue: asyncio.Queue[SpeechRecognitionResult],
        started_ns: int,
    ) -> None:
        self.session = session
        self.ws = ws
        self.cancellation = cancellation
        self.queue = queue
        self.started_ns = started_ns
        self.last_push_ns: Optional[int] = None
        self.next_sequence = 0
        self.closed = False
        self.eof = False
        self.error: Optional[Exception] = None
        self.recv_task: Optional[asyncio.Task[None]] = None
