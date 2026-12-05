"""Exotel Voice AI (AgentStream / Voicebot) bidirectional WebSocket protocol handler.

Implements the official Exotel AgentStream / Voicebot protocol:
- Audio Format: 16-bit signed linear PCM (slin) little-endian Base64-encoded.
- Sample Rates: 8000, 16000 (standard), or 24000 Hz.
- Framing Constraints: Multiples of 320 bytes (e.g. 3.2 KB ~100ms chunks).
- Events: connected, start, media, dtmf, CLEAR (interruption buffer flush), stop.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import Any, Callable, Dict, List, Optional

from src.telephony.codecs import AudioResampler

logger = logging.getLogger(__name__)


class ExotelVoiceStreamHandler:
    """Manages the real-time WebSocket state machine for Exotel Voicebot bidirectional streaming."""

    def __init__(
        self,
        sample_rate: int = 16000,
        websocket_sender: Optional[Callable[[str], Any]] = None,
        on_audio_frame: Optional[Callable[[bytes], None]] = None,
        on_dtmf: Optional[Callable[[str], None]] = None,
        on_stop: Optional[Callable[[], None]] = None,
        expected_call_sid: Optional[str] = None,
    ):
        self.sample_rate = sample_rate
        self.websocket_sender = websocket_sender
        self.on_audio_frame = on_audio_frame
        self.on_dtmf = on_dtmf
        self.on_stop = on_stop
        self.expected_call_sid = expected_call_sid

        self.call_sid: Optional[str] = None
        self.custom_parameters: Dict[str, str] = {}
        self.is_connected: bool = False
        self.is_started: bool = False
        self.is_stopped: bool = False
        self.barge_in_clears_sent: int = 0
        self._cancellation_callbacks: List[Callable[[], None]] = []

    def register_cancellation_callback(self, cb: Callable[[], None]) -> None:
        self._cancellation_callbacks.append(cb)

    async def handle_message(self, message_raw: str) -> Dict[str, Any]:
        """Dispatches incoming message from Exotel Voicebot WebSocket with strict lifecycle & framing checks."""
        try:
            data = json.loads(message_raw)
        except json.JSONDecodeError as err:
            logger.error("Invalid JSON from Exotel WebSocket: %s", err)
            return {"status": "error", "error": "MALFORMED_JSON", "message": str(err)}

        event = data.get("event")
        if not event:
            return {"status": "error", "error": "MISSING_EVENT_FIELD"}

        # Lifecycle checks
        if self.is_stopped:
            return {"status": "error", "error": "STREAM_ALREADY_STOPPED"}

        if event in ("media", "dtmf") and not self.is_started:
            return {"status": "error", "error": "UNEXPECTED_EVENT_BEFORE_START"}

        if event == "connected":
            self.is_connected = True
            return {"status": "ok", "event": "connected"}

        elif event == "start":
            if self.is_started:
                return {"status": "error", "error": "DUPLICATE_START_REJECTED"}
            start_obj = data.get("start") if isinstance(data.get("start"), dict) else {}
            incoming_sid = data.get("callSid") or start_obj.get("callSid") or start_obj.get("call_sid") or data.get("call_sid")
            if self.expected_call_sid and incoming_sid != self.expected_call_sid:
                logger.error("Exotel Call SID mismatch: expected %s, got %s", self.expected_call_sid, incoming_sid)
                return {"status": "error", "error": "CALL_SID_MISMATCH"}
            self.call_sid = incoming_sid
            self.custom_parameters = (
                start_obj.get("custom_parameters")
                or data.get("custom_parameters")
                or data.get("customParameters")
                or start_obj.get("customParameters")
                or {}
            )
            self.is_started = True
            return {"status": "ok", "event": "start", "call_sid": self.call_sid}

        elif event == "media":
            payload_b64 = data.get("media", {}).get("payload", "") or data.get("chunk", "")
            if not payload_b64:
                return {"status": "error", "error": "EMPTY_PAYLOAD"}

            try:
                pcm_bytes = base64.b64decode(payload_b64, validate=True)
            except Exception as e:
                return {"status": "error", "error": f"INVALID_BASE64: {e}"}

            # Framing & alignment validation
            if len(pcm_bytes) == 0:
                return {"status": "error", "error": "EMPTY_AUDIO_FRAME"}

            if len(pcm_bytes) > 65536:
                return {"status": "error", "error": "FRAME_SIZE_EXCEEDS_MAX"}

            if len(pcm_bytes) % 2 != 0:
                return {"status": "error", "error": "UNALIGNED_PCM_FRAME"}

            if self.on_audio_frame:
                self.on_audio_frame(pcm_bytes)

            return {
                "status": "ok",
                "event": "media",
                "bytes_received": len(pcm_bytes),
                "timestamp": data.get("media", {}).get("timestamp"),
            }

        elif event == "dtmf":
            digit = data.get("digit") or data.get("dtmf", {}).get("digit", "")
            if self.on_dtmf and digit:
                self.on_dtmf(digit)
            return {"status": "ok", "event": "dtmf", "digit": digit}

        elif event == "stop":
            self.is_stopped = True
            if self.on_stop:
                self.on_stop()
            return {"status": "ok", "event": "stop"}

        return {"status": "ignored", "event": event}

    async def send_media(self, pcm_bytes: bytes, source_rate: Optional[int] = None) -> Optional[str]:
        """Encodes linear PCM16 chunk and ensures byte alignment (multiples of 320 bytes)."""
        if not self.is_started or self.is_stopped:
            return None

        rate = source_rate or self.sample_rate
        if rate != self.sample_rate:
            pcm_bytes = AudioResampler.resample_pcm16(pcm_bytes, in_rate=rate, out_rate=self.sample_rate)

        # Enforce Exotel 320-byte framing constraint (pad with zero if needed)
        remainder = len(pcm_bytes) % 320
        if remainder != 0:
            padding_len = 320 - remainder
            pcm_bytes += b"\x00" * padding_len

        b64_payload = base64.b64encode(pcm_bytes).decode("utf-8")
        payload = json.dumps({
            "event": "media",
            "media": {
                "payload": b64_payload
            }
        })

        if self.websocket_sender:
            res = self.websocket_sender(payload)
            if asyncio.iscoroutine(res):
                res = await res
            if res is False or (hasattr(res, "dispatched") and not res.dispatched):
                return None

        return payload

    async def handle_barge_in(self) -> str:
        """Sends official Exotel CLEAR packet to flush bot playback buffer on user interruption."""
        for cb in self._cancellation_callbacks:
            try:
                cb()
            except Exception as e:
                logger.error("Error executing Exotel cancellation callback: %s", e)

        clear_payload = json.dumps({
            "event": "CLEAR"
        })

        if self.websocket_sender:
            res = self.websocket_sender(clear_payload)
            if asyncio.iscoroutine(res):
                res = await res
            if res is False or (hasattr(res, "dispatched") and not res.dispatched):
                return ""

        self.barge_in_clears_sent += 1
        return clear_payload
