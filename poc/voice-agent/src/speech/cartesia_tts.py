"""Cartesia Sonic-3 streaming text-to-speech provider adapter."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import uuid
from typing import Any, AsyncIterator, Optional

import websockets
from livekit.plugins import cartesia as lk_cartesia

from src.speech.base import BaseTTS, TTSAudioChunk
from src.speech.deepgram_stt import MissingCredentialsError
from src.core.qualification_guardrails import (
    CartesiaSessionCreditTracker,
    ReservationOutcome,
)
from src.core.transport import TransportMode


class CartesiaTTS(BaseTTS):
    """Cartesia Sonic streaming TTS adapter based on State-Space Models."""

    CARTESIA_WSS_ENDPOINT = "wss://api.cartesia.ai/tts/websocket"

    def __init__(
        self,
        model_id: str = "sonic-3",
        voice_id: str = "a0e99841-438c-4a64-b679-ae501e7d6091",
        sample_rate: int = 24000,
        encoding: str = "pcm_s16le",
        api_key_env: str = "CARTESIA_API_KEY",
        api_key: Optional[str] = None,
        credit_tracker: Optional[CartesiaSessionCreditTracker] = None,
        transport_mode: TransportMode = TransportMode.LIVE,
        connect_timeout_sec: float = 10.0,
        send_timeout_sec: float = 5.0,
        recv_timeout_sec: float = 30.0,
    ):
        self.model_id = model_id
        self.voice_id = voice_id
        self.sample_rate = sample_rate
        self.encoding = encoding
        self.api_key_env = api_key_env
        self._api_key = api_key or os.environ.get(api_key_env)
        self.credit_tracker = credit_tracker
        self._transport_mode = transport_mode
        self.is_connected = False
        self._interrupted = False
        self._ws: Optional[websockets.WebSocketClientProtocol] = None
        self._active_context_id: Optional[str] = None
        self.connect_timeout_sec = max(0.01, float(connect_timeout_sec))
        self.send_timeout_sec = max(0.01, float(send_timeout_sec))
        self.recv_timeout_sec = max(0.01, float(recv_timeout_sec))

    def build_payload(self, text: str, context_id: Optional[str] = None) -> dict:
        """Constructs Cartesia streaming JSON payload."""
        payload = {
            "model_id": self.model_id,
            "transcript": text,
            "voice": {
                "mode": "id",
                "id": self.voice_id,
            },
            "output_format": {
                "container": "raw",
                "encoding": self.encoding,
                "sample_rate": self.sample_rate,
            },
        }
        if context_id:
            payload["context_id"] = context_id
        return payload

    def to_livekit_tts(self) -> lk_cartesia.TTS:
        """Creates an official LiveKit Agents Cartesia TTS plugin instance."""
        if not self._api_key:
            raise MissingCredentialsError(provider="cartesia", env_var=self.api_key_env)
        return lk_cartesia.TTS(
            model=self.model_id,
            voice=self.voice_id,
            sample_rate=self.sample_rate,
            api_key=self._api_key,
        )

    def build_ws_url(self) -> str:
        """Returns Cartesia WSS URL without embedding secrets in query parameters."""
        return f"{self.CARTESIA_WSS_ENDPOINT}?cartesia_version=2024-06-10"

    def build_ws_headers(self) -> dict:
        """Returns Cartesia authentication headers (API key sent out of query URL)."""
        if not self._api_key:
            raise MissingCredentialsError(provider="cartesia", env_var=self.api_key_env)
        return {
            "X-API-Key": self._api_key,
            "Cartesia-Version": "2024-06-10",
        }

    async def initialize(self) -> None:
        if not self._api_key:
            raise MissingCredentialsError(provider="cartesia", env_var=self.api_key_env)
        if self.credit_tracker is not None:
            with self.credit_tracker._lock:
                self.credit_tracker._assert_credit_balance_before_reserve_locked(
                    additional_chars=0,
                    transport_mode=self._transport_mode,
                )

        # Pass API key strictly via WebSocket headers rather than query-string URLs (AUD-E-003)
        url = self.build_ws_url()
        ws_headers = self.build_ws_headers()
        try:
            self._ws = await asyncio.wait_for(
                websockets.connect(url, additional_headers=ws_headers),
                timeout=self.connect_timeout_sec,
            )
            self.is_connected = True
            self._interrupted = False
        except asyncio.CancelledError:
            self.is_connected = False
            raise
        except Exception as e:
            self.is_connected = False
            raise ConnectionError(f"Failed to connect to Cartesia streaming WebSocket: {type(e).__name__}") from e

    async def synthesize_stream(self, text: str) -> AsyncIterator[TTSAudioChunk]:
        """Streams audio chunks from Cartesia WebSocket with fail-closed credit enforcement."""
        if not self.is_connected or not self._ws:
            return

        turn_res = None
        if self.credit_tracker is not None:
            turn_res = self.credit_tracker.reserve_turn(
                transport_mode=self._transport_mode,
                initial_chars=len(text),
            )

        self._interrupted = False
        context_id = str(uuid.uuid4())
        self._active_context_id = context_id
        payload = self.build_payload(text, context_id=context_id)
        completed_cleanly = False

        try:
            await asyncio.wait_for(self._ws.send(json.dumps(payload)), timeout=self.send_timeout_sec)
            while not self._interrupted:
                msg = await asyncio.wait_for(self._ws.recv(), timeout=self.recv_timeout_sec)
                if isinstance(msg, bytes):
                    # Binary PCM chunk
                    yield TTSAudioChunk(
                        audio_bytes=msg,
                        sample_rate=self.sample_rate,
                        is_final=False,
                        format=self.encoding,
                    )
                elif isinstance(msg, str):
                    data = json.loads(msg)
                    if data.get("context_id") != context_id:
                        continue
                    if data.get("done", False):
                        completed_cleanly = True
                        yield TTSAudioChunk(
                            audio_bytes=b"",
                            sample_rate=self.sample_rate,
                            is_final=True,
                            format=self.encoding,
                        )
                        break
                    # If data chunk contains base64 audio
                    b64_data = data.get("data")
                    if b64_data:
                        raw_bytes = base64.b64decode(b64_data)
                        yield TTSAudioChunk(
                            audio_bytes=raw_bytes,
                            sample_rate=self.sample_rate,
                            is_final=False,
                            format=self.encoding,
                        )
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError as exc:
            self.is_connected = False
            await self._close_ws_silently()
            raise TimeoutError("Cartesia TTS WebSocket operation timed out") from exc
        except websockets.ConnectionClosed as exc:
            self.is_connected = False
            await self._close_ws_silently()
            rcvd = getattr(exc, "rcvd", None)
            if rcvd is not None and getattr(rcvd, "code", None) in (1000, 1001):
                # Clean server close before `done`: stream EOF, not a raised
                # transport error. The finally block finalizes credit as
                # AMBIGUOUS (unless completed_cleanly), and session-level
                # consumers fail closed on the missing final chunk.
                return
            raise ConnectionError(f"Cartesia TTS WebSocket closed ({type(exc).__name__})") from exc
        finally:
            self._active_context_id = None
            if self.credit_tracker is not None and turn_res is not None:
                if completed_cleanly:
                    outcome = ReservationOutcome.CONFIRMED
                elif self._interrupted:
                    outcome = ReservationOutcome.CANCELLED
                else:
                    outcome = ReservationOutcome.AMBIGUOUS
                self.credit_tracker.finalize_turn(turn_id=turn_res.turn_id, outcome=outcome)

    async def _close_ws_silently(self) -> None:
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await asyncio.wait_for(ws.close(), timeout=2.0)
            except Exception:
                pass

    async def interrupt(self) -> None:
        """Flushes ongoing speech and cancels Cartesia synthesis context."""
        self._interrupted = True
        if self._ws and self._active_context_id:
            try:
                cancel_payload = {"context_id": self._active_context_id, "cancel": True}
                await asyncio.wait_for(self._ws.send(json.dumps(cancel_payload)), timeout=min(self.send_timeout_sec, 2.0))
            except Exception:
                pass
            self._active_context_id = None

    async def close(self) -> None:
        self.is_connected = False
        self._interrupted = True
        await self._close_ws_silently()
