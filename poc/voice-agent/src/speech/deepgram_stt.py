"""Deepgram Nova-3 and Flux streaming speech recognition provider adapter."""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any, AsyncIterator, Dict, Optional
from urllib.parse import urlencode

import websockets
from livekit.plugins import deepgram as lk_deepgram

from src.speech.base import BaseSTT, STTResult


class DeepgramLimitExceededError(RuntimeError):
    """Raised when Deepgram STT session or audio duration limits are exceeded."""


class DeepgramTransportError(RuntimeError):
    """Structured, sanitized transport error raised by DeepgramSTT."""

    def __init__(self, message: str, *, error_code: str = "DEEPGRAM_TRANSPORT_ERROR") -> None:
        super().__init__(message)
        self.error_code = error_code


class DeepgramConnectionClosedError(DeepgramTransportError):
    """Raised when DeepgramSTT WebSocket is closed or disconnects during transmission."""

    def __init__(self, message: str = "Deepgram STT WebSocket connection is closed.") -> None:
        super().__init__(message, error_code="DEEPGRAM_WS_CLOSED")


class MissingCredentialsError(Exception):
    def __init__(self, provider: str, env_var: str):
        super().__init__(
            f"Provider '{provider}' requires credential environment variable '{env_var}'. "
            "To test in development without paid credentials, set provider to 'mock'."
        )
        self.provider = provider
        self.env_var = env_var


class DeepgramSTT(BaseSTT):
    """Deepgram real-time streaming STT adapter supporting Nova-3 and Flux conversational models."""

    DEEPGRAM_WSS_ENDPOINT = "wss://api.deepgram.com/v1/listen"

    def __init__(
        self,
        model: str = "nova-3",
        language: str = "en",
        punctuate: bool = True,
        endpointing_ms: int = 300,
        sample_rate: int = 16000,
        api_key_env: str = "DEEPGRAM_API_KEY",
        api_key: Optional[str] = None,
        max_session_duration_sec: Optional[float] = None,
        max_audio_duration_sec: Optional[float] = None,
        channels: int = 1,
        sample_width_bytes: int = 2,
        connect_timeout_sec: float = 10.0,
        send_timeout_sec: float = 5.0,
        recv_timeout_sec: float = 30.0,
    ):
        self.model = model
        self.language = language
        self.punctuate = punctuate
        self.endpointing_ms = endpointing_ms
        self.sample_rate = sample_rate
        self.api_key_env = api_key_env
        self._api_key = api_key or os.environ.get(api_key_env)
        self.max_session_duration_sec = float(max_session_duration_sec) if max_session_duration_sec is not None else None
        self.max_audio_duration_sec = float(max_audio_duration_sec) if max_audio_duration_sec is not None else None
        self.channels = max(1, int(channels))
        self.sample_width_bytes = max(1, int(sample_width_bytes))
        self._bytes_per_second = float(self.sample_rate * self.channels * self.sample_width_bytes)
        self._session_started_at: Optional[float] = None
        self._total_audio_bytes: int = 0
        self._confirmed_audio_bytes: int = 0
        self._attempted_audio_bytes: int = 0
        self._ambiguous_audio_bytes: int = 0
        self._failed_untransmitted_bytes: int = 0
        self._checkpoint_seq: int = 0
        self._limit_reached: bool = False
        self.is_connected = False
        self._queue: asyncio.Queue[STTResult] = asyncio.Queue()
        self._ws: Optional[websockets.WebSocketClientProtocol] = None
        self._receive_task: Optional[asyncio.Task] = None
        self._last_error: Optional[BaseException] = None
        self._last_failure_reason: Optional[str] = None
        self._closing: bool = False
        self._truncated: bool = False
        self._saw_final_result: bool = False
        self.connect_timeout_sec = max(0.01, float(connect_timeout_sec))
        self.send_timeout_sec = max(0.01, float(send_timeout_sec))
        self.recv_timeout_sec = max(0.01, float(recv_timeout_sec))

    @property
    def audio_duration_sec(self) -> float:
        return self._total_audio_bytes / self._bytes_per_second if self._bytes_per_second > 0 else 0.0

    @property
    def session_elapsed_sec(self) -> float:
        if self._session_started_at is None:
            return 0.0
        return max(0.0, time.monotonic() - self._session_started_at)

    @property
    def limit_reached(self) -> bool:
        return self._limit_reached

    def next_checkpoint_sequence(self) -> int:
        self._checkpoint_seq += 1
        return self._checkpoint_seq

    def usage_snapshot(self) -> Dict[str, Any]:
        confirmed_sec = self._confirmed_audio_bytes / self._bytes_per_second if self._bytes_per_second > 0 else 0.0
        ambiguous_sec = self._ambiguous_audio_bytes / self._bytes_per_second if self._bytes_per_second > 0 else 0.0
        if self._ambiguous_audio_bytes > 0:
            tx_status = "AMBIGUOUS"
        elif self._confirmed_audio_bytes > 0:
            tx_status = "CONFIRMED"
        else:
            tx_status = "IDLE"
        return {
            "provider": "deepgram",
            "total_audio_bytes": self._total_audio_bytes,
            "confirmed_audio_bytes": self._confirmed_audio_bytes,
            "confirmed_audio_duration_sec": round(confirmed_sec, 4),
            "attempted_audio_bytes": self._attempted_audio_bytes,
            "ambiguous_audio_bytes": self._ambiguous_audio_bytes,
            "ambiguous_audio_duration_sec": round(ambiguous_sec, 4),
            "failed_untransmitted_bytes": self._failed_untransmitted_bytes,
            "audio_duration_sec": round(self.audio_duration_sec, 4),
            "session_elapsed_sec": round(self.session_elapsed_sec, 4),
            "max_audio_duration_sec": self.max_audio_duration_sec,
            "max_session_duration_sec": self.max_session_duration_sec,
            "limit_reached": self._limit_reached,
            "last_failure_reason": self._last_failure_reason,
            "transmission_accounting_status": tx_status,
            "checkpoint_sequence": self._checkpoint_seq,
        }

    def get_connection_url(self) -> str:
        """Constructs the WebSocket query parameter string."""
        params = {
            "model": self.model,
            "language": self.language,
            "punctuate": str(self.punctuate).lower(),
            "interim_results": "true",
            "encoding": "linear16",
            "sample_rate": str(self.sample_rate),
            "endpointing": str(self.endpointing_ms),
        }
        if "flux" in self.model.lower():
            params["conversational"] = "true"
        return f"{self.DEEPGRAM_WSS_ENDPOINT}?{urlencode(params)}"

    def to_livekit_stt(self) -> lk_deepgram.STT:
        """Creates an official LiveKit Agents Deepgram STT plugin instance."""
        if not self._api_key:
            raise MissingCredentialsError(provider="deepgram", env_var=self.api_key_env)
        return lk_deepgram.STT(
            model=self.model,
            language=self.language,
            api_key=self._api_key,
            sample_rate=self.sample_rate,
            punctuate=self.punctuate,
        )

    def _check_limits_or_raise(self, incoming_bytes: int = 0) -> None:
        if self._limit_reached:
            raise DeepgramLimitExceededError("Deepgram STT session limit already reached; refusing further audio.")
        if self.max_session_duration_sec is not None and self._session_started_at is not None:
            if self.session_elapsed_sec >= self.max_session_duration_sec:
                self._limit_reached = True
                raise DeepgramLimitExceededError(
                    f"Deepgram STT session duration ({self.session_elapsed_sec:.2f}s) exceeded cap ({self.max_session_duration_sec:.2f}s)."
                )
        if self.max_audio_duration_sec is not None and self._bytes_per_second > 0:
            projected_sec = (self._total_audio_bytes + max(0, incoming_bytes)) / self._bytes_per_second
            if projected_sec > self.max_audio_duration_sec:
                self._limit_reached = True
                raise DeepgramLimitExceededError(
                    f"Deepgram STT audio duration ({projected_sec:.2f}s) exceeded cap ({self.max_audio_duration_sec:.2f}s)."
                )

    def _record_sanitized_failure(self, code: str, exc: Optional[BaseException] = None) -> str:
        """Record a sanitized failure reason without exposing credentials or audio content."""
        reason = f"{code}: {type(exc).__name__}" if exc is not None else code
        self._last_failure_reason = reason
        return reason

    async def initialize(self) -> None:
        """Connects real-time WebSocket to Deepgram if credentials available."""
        if not self._api_key:
            raise MissingCredentialsError(provider="deepgram", env_var=self.api_key_env)
        if self._session_started_at is None:
            self._session_started_at = time.monotonic()
        self._check_limits_or_raise(0)
        await self._cleanup_connection(send_close_stream=False)
        self._last_error = None
        self._last_failure_reason = None
        self._closing = False
        self._truncated = False
        self._saw_final_result = False

        url = self.get_connection_url()
        headers = {"Authorization": f"Token {self._api_key}"}

        try:
            self._ws = await asyncio.wait_for(
                websockets.connect(url, additional_headers=headers),
                timeout=self.connect_timeout_sec,
            )
            self.is_connected = True
            self._receive_task = asyncio.create_task(self._receive_loop())
        except asyncio.CancelledError:
            self.is_connected = False
            raise
        except Exception as e:
            self.is_connected = False
            self._record_sanitized_failure("INIT_FAILED", e)
            raise DeepgramTransportError(
                f"Failed to connect to Deepgram streaming WebSocket ({type(e).__name__})",
                error_code="DEEPGRAM_CONNECT_FAILED",
            ) from e

    async def _receive_loop(self) -> None:
        """Reads transcript frames from Deepgram WebSocket."""
        try:
            while self.is_connected and self._ws:
                msg = await asyncio.wait_for(self._ws.recv(), timeout=self.recv_timeout_sec)
                if not isinstance(msg, str):
                    continue
                try:
                    data = json.loads(msg)
                except json.JSONDecodeError:
                    continue
                if not isinstance(data, dict):
                    continue
                channel = data.get("channel")
                if not isinstance(channel, dict):
                    continue
                alternatives = channel.get("alternatives")
                if not isinstance(alternatives, list) or not alternatives:
                    continue
                alt = alternatives[0]
                if not isinstance(alt, dict):
                    continue
                transcript = alt.get("transcript", "")
                is_final = bool(data.get("is_final", False))
                confidence = float(alt.get("confidence", 0.0) or 0.0)
                end_of_turn = bool(data.get("speech_final", False))

                if transcript:
                    res = STTResult(
                        text=str(transcript),
                        is_final=is_final,
                        confidence=confidence,
                        end_of_turn=end_of_turn,
                    )
                    if is_final:
                        self._saw_final_result = True
                    await self._queue.put(res)
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError as exc:
            self.is_connected = False
            self._record_sanitized_failure("RECEIVE_TIMEOUT", exc)
            self._last_error = DeepgramTransportError(
                f"Deepgram STT receive timed out after {self.recv_timeout_sec}s",
                error_code="DEEPGRAM_RECEIVE_TIMEOUT",
            )
        except websockets.ConnectionClosed as exc:
            self.is_connected = False
            rcvd = getattr(exc, "rcvd", None)
            if rcvd is not None and getattr(rcvd, "code", None) in (1000, 1001):
                # Clean server close (normal/going-away): stream EOF, not a
                # transport failure. Queued results still drain via
                # stream_results without raising — unless the close was not
                # client-initiated and no final result ever arrived, which
                # stream_results surfaces as truncation (review M-4).
                self._record_sanitized_failure("WS_CLOSED_CLEAN", exc)
                if not self._closing:
                    self._truncated = True
            else:
                self._record_sanitized_failure("WS_CLOSED", exc)
                self._last_error = DeepgramConnectionClosedError(
                    f"Deepgram STT WebSocket closed during receive ({type(exc).__name__})."
                )
        except Exception as exc:
            self.is_connected = False
            self._record_sanitized_failure("RECEIVE_ERROR", exc)
            self._last_error = DeepgramTransportError(
                f"Deepgram STT receive failed ({type(exc).__name__})",
                error_code="DEEPGRAM_RECEIVE_ERROR",
            )

    async def push_audio(self, chunk: bytes) -> None:
        """Streams raw linear16 PCM audio frames to Deepgram over WebSocket."""
        if self._limit_reached:
            self._failed_untransmitted_bytes += len(chunk)
            raise DeepgramLimitExceededError("Deepgram STT session limit already reached; refusing further audio.")
        if not self.is_connected or self._ws is None:
            self._failed_untransmitted_bytes += len(chunk)
            self._record_sanitized_failure("WS_NOT_CONNECTED")
            raise DeepgramConnectionClosedError("Deepgram STT WebSocket is not connected.")
        try:
            self._check_limits_or_raise(len(chunk))
        except DeepgramLimitExceededError:
            self._failed_untransmitted_bytes += len(chunk)
            await self.close()
            raise

        # Conservative accounting: track attempted bytes before send; confirm or mark ambiguous after send.
        chunk_len = len(chunk)
        self._attempted_audio_bytes += chunk_len
        self._total_audio_bytes += chunk_len
        try:
            await asyncio.wait_for(self._ws.send(chunk), timeout=self.send_timeout_sec)
        except asyncio.CancelledError:
            self._ambiguous_audio_bytes += chunk_len
            self.is_connected = False
            self._record_sanitized_failure("SEND_CANCELLED")
            await self._cleanup_connection(send_close_stream=False)
            raise
        except asyncio.TimeoutError as exc:
            self._ambiguous_audio_bytes += chunk_len
            self.is_connected = False
            self._record_sanitized_failure("SEND_TIMEOUT", exc)
            await self._cleanup_connection(send_close_stream=False)
            raise DeepgramTransportError(
                f"Deepgram STT WebSocket send timed out after {self.send_timeout_sec}s.",
                error_code="DEEPGRAM_SEND_TIMEOUT",
            ) from exc
        except websockets.ConnectionClosed as exc:
            self._ambiguous_audio_bytes += chunk_len
            self.is_connected = False
            self._record_sanitized_failure("WS_CLOSED_ON_SEND", exc)
            await self._cleanup_connection(send_close_stream=False)
            raise DeepgramConnectionClosedError(
                f"Deepgram STT WebSocket closed during send ({type(exc).__name__})."
            ) from exc
        except Exception as exc:
            self._ambiguous_audio_bytes += chunk_len
            self.is_connected = False
            self._record_sanitized_failure("SEND_ERROR", exc)
            await self._cleanup_connection(send_close_stream=False)
            raise DeepgramTransportError(
                f"Deepgram STT WebSocket send failed ({type(exc).__name__}).",
                error_code="DEEPGRAM_SEND_ERROR",
            ) from exc
        self._confirmed_audio_bytes += chunk_len

    async def stream_results(self) -> AsyncIterator[STTResult]:
        """Yields transcript results from the receive queue and surfaces unexpected receive failures."""
        while self.is_connected or not self._queue.empty():
            try:
                result = await asyncio.wait_for(self._queue.get(), timeout=0.1)
                yield result
                self._queue.task_done()
            except asyncio.TimeoutError:
                if not self.is_connected:
                    break
                await asyncio.sleep(0.01)
        if self._last_error is not None:
            raise self._last_error
        if self._truncated and not self._saw_final_result:
            raise DeepgramConnectionClosedError(
                "Deepgram STT WebSocket closed cleanly before any final result (truncated stream)."
            )

    async def _cleanup_connection(self, *, send_close_stream: bool = True) -> None:
        """Idempotently cancel/await receive task and close WebSocket without masking caller exceptions."""
        if self._closing:
            return
        self._closing = True
        try:
            self.is_connected = False
            task = self._receive_task
            self._receive_task = None
            if task is not None and not task.done() and task is not asyncio.current_task():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
            ws = self._ws
            self._ws = None
            if ws is not None:
                try:
                    if send_close_stream:
                        await asyncio.wait_for(ws.send(json.dumps({"type": "CloseStream"})), timeout=2.0)
                    await asyncio.wait_for(ws.close(), timeout=2.0)
                except Exception:
                    pass
        finally:
            self._closing = False

    async def close(self) -> None:
        await self._cleanup_connection(send_close_stream=True)
