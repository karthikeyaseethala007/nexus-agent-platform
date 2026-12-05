"""
ElevenLabs Streaming TTS Adapter (Phase 3C.2).

Protocol Notes Verified Against `livekit-plugins-elevenlabs==1.8.13` & Phase 3B Audit:
- Negotiates explicit `output_format=pcm_<rate>` (`pcm_16000` or `pcm_24000`) in the
  `/stream-input` WebSocket URL so ElevenLabs does NOT default to MP3 (`mp3_22050_32`).
- Cancellation Behavior Difference (documented): ElevenLabs single-context `/stream-input`
  does not support a per-context `"cancel": true` JSON command (unlike Cartesia).
  Calling `CancellationContext.cancel()` immediately halts downstream chunk delivery AND
  closes the WebSocket connection to stop upstream synthesis.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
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
from src.voice_engine.qualification_guardrails import QualificationGuardrailError


class ElevenLabsStreamingTTS(StreamingTTSEngine):
    """ElevenLabs WebSocket `/stream-input` TTS implementing Nexus `StreamingTTSEngine`."""

    ELEVENLABS_WSS_BASE = "wss://api.elevenlabs.io/v1/text-to-speech"
    SUPPORTED_SAMPLE_RATES = (16000, 24000)

    def __init__(
        self,
        *,
        engine_id: str = "elevenlabs-turbo-v2_5",
        model_id: str = "eleven_turbo_v2_5",
        native_sample_rate: int = 24000,
        api_key_env: str = "ELEVENLABS_API_KEY",
        api_key: Optional[str] = None,
        max_concurrent_streams: int = 8,
        connect_timeout_sec: float = 5.0,
        close_timeout_sec: float = 2.0,
        max_buffer_bytes: int = 262144,
        ws_connector: Optional[WebSocketConnector] = None,
        require_guardrail: bool = False,
    ) -> None:
        self._engine_id = engine_id
        self.model_id = model_id
        self.native_sample_rate = native_sample_rate
        self.api_key_env = api_key_env
        self._explicit_api_key = api_key
        self._max_concurrent_streams = max_concurrent_streams
        self._connect_timeout_sec = connect_timeout_sec
        self._close_timeout_sec = close_timeout_sec
        self._max_buffer_bytes = max_buffer_bytes
        self._ws_connector = ws_connector or default_websocket_connector
        self._require_guardrail = bool(require_guardrail)

        self._active_streams = 0
        self._open_sockets: set[ProviderWebSocketConnection] = set()
        self._last_ttfa_ms: Optional[float] = None
        self._last_error_code: Optional[str] = None

    @property
    def transport_mode(self) -> TransportMode:
        return resolve_engine_transport_mode(self)

    def capabilities(self) -> SpeechEngineCapabilities:
        return SpeechEngineCapabilities(
            engine_id=self._engine_id,
            provider_name=f"elevenlabs:{self.model_id}",
            is_mock=False,
            supported_operations=(EngineOperation.STREAMING_TTS,),
            native_sample_rate=self.native_sample_rate,
            supported_sample_rates=self.SUPPORTED_SAMPLE_RATES,
            supported_channels=(1,),
            supported_encodings=(AudioEncoding.PCM_S16LE,),
            supports_true_token_streaming=True,
            supports_mid_stream_cancel=False,  # Socket-close teardown only on /stream-input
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

    def build_ws_url(self, *, voice_id: str, sample_rate: int) -> str:
        """Explicitly negotiates `output_format=pcm_<rate>` (never defaulting to MP3)."""
        return (
            f"{self.ELEVENLABS_WSS_BASE}/{voice_id}/stream-input"
            f"?model_id={self.model_id}&output_format=pcm_{sample_rate}"
        )

    def build_ws_headers(self, api_key: str) -> Dict[str, str]:
        return {"xi-api-key": api_key}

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
            provider_name="elevenlabs",
        )
        if self._active_streams >= self._max_concurrent_streams:
            raise SpeechBackpressureError(
                f"ElevenLabs concurrency saturated ({self._max_concurrent_streams})."
            )
        api_key = resolve_provider_api_key(
            explicit_key=self._explicit_api_key,
            env_var=self.api_key_env,
            provider_name="elevenlabs",
        )

        url = self.build_ws_url(voice_id=request.voice_id, sample_rate=request.target_sample_rate)
        headers = self.build_ws_headers(api_key)
        try:
            ws, _ = await asyncio.wait_for(
                execute_guarded_ws_connect(
                    connector=self._ws_connector,
                    provider_name="elevenlabs",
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
            self._last_error_code = "ELEVENLABS_CONNECT_TIMEOUT"
            raise SpeechTimeoutError("ElevenLabs WebSocket connect timed out.") from exc
        except Exception as exc:
            self._last_error_code = type(exc).__name__
            raise normalize_provider_error("elevenlabs", exc) from exc

        self._active_streams += 1
        self._open_sockets.add(ws)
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

        try:
            # BOS + prompt chunk + EOS per ElevenLabs `/stream-input` protocol
            await ws.send_text(
                json.dumps(
                    {
                        "text": " ",
                        "voice_settings": {"stability": 0.5, "similarity_boost": 0.8},
                        "generation_config": {"chunk_length_schedule": [120, 160, 250, 290]},
                    }
                )
            )
            await ws.send_text(json.dumps({"text": request.text + " ", "try_trigger_generation": True}))
            await ws.send_text(json.dumps({"text": ""}))

            while True:
                if cancellation.is_cancelled:
                    await ws.close()
                    cancellation.mark_completed()
                    break

                elapsed_sec = (time.monotonic_ns() - start_ns) / 1_000_000_000.0
                remaining = deadline_sec - elapsed_sec
                if remaining <= 0:
                    self._last_error_code = "ELEVENLABS_TIMEOUT"
                    raise SpeechTimeoutError(f"ElevenLabs stream exceeded {request.timeout_ms}ms timeout.")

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
                    self._last_error_code = "ELEVENLABS_TIMEOUT"
                    raise SpeechTimeoutError(f"ElevenLabs stream timed out after {request.timeout_ms}ms.")

                if cancellation.is_cancelled or cancel_task in done_tasks:
                    await ws.close()
                    cancellation.mark_completed()
                    break

                msg = recv_task.result()
                if msg is None:
                    raise SpeechProviderFailureError("ElevenLabs WebSocket closed unexpectedly before isFinal.")
                if not isinstance(msg, str):
                    continue

                data = json.loads(msg)
                if data.get("error"):
                    self._last_error_code = "ELEVENLABS_UPSTREAM_ERROR"
                    raise SpeechProviderFailureError(f"ElevenLabs upstream error: {data.get('message') or data.get('error')}")

                b64_audio = data.get("audio")
                stream_done = bool(data.get("isFinal", False))
                if b64_audio:
                    try:
                        raw_pcm = base64.b64decode(b64_audio)
                        frames = accumulator.push(raw_pcm)
                    except (ValueError, BufferError) as exc:
                        raise SpeechProviderFailureError(f"ElevenLabs invalid PCM payload: {exc}") from exc
                    for frame_bytes in frames:
                        if cancellation.is_cancelled:
                            await ws.close()
                            cancellation.mark_completed()
                            return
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

                if stream_done:
                    tail_frames = accumulator.flush_final_padded()
                    proc_ms = (time.monotonic_ns() - start_ns) / 1_000_000.0
                    audio_dur_ms = max(0.001, (total_pcm_bytes / (2 * request.target_sample_rate)) * 1000.0)
                    rtf = proc_ms / audio_dur_ms
                    final_bytes = tail_frames[0] if tail_frames else (b"\x00" * accumulator.frame_bytes)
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
                        audio_bytes=final_bytes,
                        sample_rate=request.target_sample_rate,
                        channels=1,
                        encoding=AudioEncoding.PCM_S16LE,
                        frame_duration_ms=20,
                        is_final=True,
                        ttfa_ms=ttfa_ms if sequence == 0 else None,
                        processing_time_ms=proc_ms,
                        rtf=rtf,
                    )
                    self._last_error_code = None
                    break
        except (SpeechTimeoutError, SpeechProviderFailureError, SpeechBackpressureError):
            raise
        except Exception as exc:
            self._last_error_code = type(exc).__name__
            raise normalize_provider_error("elevenlabs", exc) from exc
        finally:
            accumulator.clear()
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
    ) -> "ElevenLabsIncrementalTTSSession":
        """
        Opens a single `/stream-input` WebSocket session sending BOS once, pushing completed
        clauses incrementally via `{"text": clause + " ", "try_trigger_generation": true}`,
        ending with EOS `{"text": ""}`, and closing the socket on cancellation.
        """
        validate_pcm16_output_request(
            sample_rate=request.target_sample_rate,
            channels=request.target_channels,
            encoding=request.target_encoding,
            supported_sample_rates=self.SUPPORTED_SAMPLE_RATES,
            provider_name="elevenlabs",
        )
        if self._active_streams >= self._max_concurrent_streams:
            raise SpeechBackpressureError(
                f"ElevenLabs concurrency saturated ({self._max_concurrent_streams})."
            )
        api_key = resolve_provider_api_key(
            explicit_key=self._explicit_api_key,
            env_var=self.api_key_env,
            provider_name="elevenlabs",
        )
        url = self.build_ws_url(voice_id=request.voice_id, sample_rate=request.target_sample_rate)
        headers = self.build_ws_headers(api_key)
        try:
            ws, _ = await asyncio.wait_for(
                execute_guarded_ws_connect(
                    connector=self._ws_connector,
                    provider_name="elevenlabs",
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
            self._last_error_code = "ELEVENLABS_CONNECT_TIMEOUT"
            raise SpeechTimeoutError("ElevenLabs WebSocket connect timed out.") from exc
        except Exception as exc:
            self._last_error_code = type(exc).__name__
            raise normalize_provider_error("elevenlabs", exc) from exc

        self._active_streams += 1
        self._open_sockets.add(ws)
        try:
            await ws.send_text(
                json.dumps(
                    {
                        "text": " ",
                        "voice_settings": {"stability": 0.5, "similarity_boost": 0.8},
                        "generation_config": {"chunk_length_schedule": [120, 160, 250, 290]},
                    }
                )
            )
        except Exception as exc:
            self._active_streams = max(0, self._active_streams - 1)
            self._open_sockets.discard(ws)
            try:
                await ws.close()
            except Exception:
                pass
            raise normalize_provider_error("elevenlabs", exc) from exc

        return ElevenLabsIncrementalTTSSession(
            adapter=self,
            ws=ws,
            request=request,
            cancellation=cancellation,
        )


class ElevenLabsIncrementalTTSSession(IncrementalTTSSession):
    """Single-connection ElevenLabs `/stream-input` incremental clause session."""

    def __init__(
        self,
        *,
        adapter: ElevenLabsStreamingTTS,
        ws: ProviderWebSocketConnection,
        request: SpeechGenerationRequest,
        cancellation: CancellationContext,
    ) -> None:
        self._adapter = adapter
        self._ws = ws
        self._request = request
        self._cancellation = cancellation
        self._send_lock = asyncio.Lock()
        self._input_ended = False
        self._cancelled = False
        self._closed = False
        self._start_ns = time.monotonic_ns()
        self._clauses_sent = 0

    async def send_text(self, text_chunk: str) -> None:
        clean = (text_chunk or "").strip()
        if not clean:
            return
        async with self._send_lock:
            if self._cancelled or self._closed or self._input_ended or not self._ws.is_open:
                return
            await self._ws.send_text(
                json.dumps({"text": clean + " ", "try_trigger_generation": True})
            )
            self._clauses_sent += 1

    async def end_input(self) -> None:
        async with self._send_lock:
            if self._cancelled or self._closed or self._input_ended:
                return
            self._input_ended = True
            if self._ws.is_open:
                await self._ws.send_text(json.dumps({"text": ""}))

    async def cancel(self, reason: str = "cancelled") -> None:
        async with self._send_lock:
            if self._cancelled:
                return
            self._cancelled = True
            try:
                await asyncio.wait_for(self._ws.close(), timeout=self._adapter._close_timeout_sec)
            except Exception:
                pass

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
                    self._adapter._last_error_code = "ELEVENLABS_TIMEOUT"
                    raise SpeechTimeoutError(f"ElevenLabs stream exceeded {self._request.timeout_ms}ms timeout.")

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
                    self._adapter._last_error_code = "ELEVENLABS_TIMEOUT"
                    raise SpeechTimeoutError(f"ElevenLabs stream timed out after {self._request.timeout_ms}ms.")

                if self._cancellation.is_cancelled or cancel_task in done_tasks:
                    await self.cancel()
                    self._cancellation.mark_completed()
                    break

                msg = recv_task.result()
                if msg is None:
                    if self._input_ended and self._clauses_sent == 0:
                        break
                    raise SpeechProviderFailureError("ElevenLabs WebSocket closed unexpectedly before isFinal.")
                if not isinstance(msg, str):
                    continue

                data = json.loads(msg)
                if data.get("error"):
                    self._adapter._last_error_code = "ELEVENLABS_UPSTREAM_ERROR"
                    raise SpeechProviderFailureError(
                        f"ElevenLabs upstream error: {data.get('message') or data.get('error')}"
                    )

                b64_audio = data.get("audio")
                stream_done = bool(data.get("isFinal", False))
                if b64_audio:
                    try:
                        raw_pcm = base64.b64decode(b64_audio)
                        frames = accumulator.push(raw_pcm)
                    except (ValueError, BufferError) as exc:
                        raise SpeechProviderFailureError(f"ElevenLabs invalid PCM payload: {exc}") from exc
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
            raise normalize_provider_error("elevenlabs", exc) from exc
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
