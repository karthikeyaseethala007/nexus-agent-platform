"""Complete Twilio Media Streams bidirectional WebSocket protocol handler.

Handles the full 6-event lifecycle documented by Twilio:
1. connected
2. start
3. media
4. dtmf
5. mark
6. stop

Features:
- Stream SID and account/call association validation.
- Sequence number tracking and out-of-order detection.
- Base64 G.711 mu-law payload validation and transcoding.
- Mark emission and acknowledgment tracking for audio synchronization.
- Active clear frame emission on barge-in with cancellation of stale audio tasks.
- Resource cleanup on stop and disconnect.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from typing import Any, Callable, Coroutine, Dict, List, Optional, Set, Tuple

from src.telephony.codecs import AudioResampler, MuLawCodec

logger = logging.getLogger(__name__)


class TwilioMediaStreamHandler:
    """Manages the full state machine of an active Twilio Media Stream WebSocket session."""

    def __init__(
        self,
        expected_account_sid: Optional[str] = None,
        expected_call_sid: Optional[str] = None,
        websocket_sender: Optional[Callable[[str], Any]] = None,
        on_audio_frame: Optional[Callable[[bytes], None]] = None,
        on_dtmf: Optional[Callable[[str], None]] = None,
        on_mark: Optional[Callable[[str], None]] = None,
        on_stop: Optional[Callable[[], None]] = None,
        target_sample_rate: int = 16000,
    ):
        self.expected_account_sid = expected_account_sid
        self.expected_call_sid = expected_call_sid
        self.websocket_sender = websocket_sender
        self.on_audio_frame = on_audio_frame
        self.on_dtmf = on_dtmf
        self.on_mark = on_mark
        self.on_stop = on_stop
        self.target_sample_rate = target_sample_rate

        # Session state
        self.stream_sid: Optional[str] = None
        self.account_sid: Optional[str] = None
        self.call_sid: Optional[str] = None
        self.custom_parameters: Dict[str, str] = {}
        self.tracks: List[str] = []

        # Sequence tracking
        self.inbound_seq_numbers: List[int] = []
        self.last_inbound_seq: int = -1
        self.outbound_seq: int = 0
        self.sequence_gaps_detected: int = 0

        # Mark tracking
        self.pending_marks: Set[str] = set()
        self.acknowledged_marks: List[str] = []

        # Lifecycle flags
        self.is_connected: bool = False
        self.is_started: bool = False
        self.is_stopped: bool = False
        self.barge_in_clears_sent: int = 0
        self.stale_audio_canceled: bool = False
        self._cancellation_callbacks: List[Callable[[], None]] = []

    def register_cancellation_callback(self, cb: Callable[[], None]) -> None:
        """Registers a callback (e.g. aborting TTS generation) triggered on barge-in."""
        self._cancellation_callbacks.append(cb)

    async def handle_message(self, message_raw: str) -> Dict[str, Any]:
        """Dispatches an incoming WebSocket message to the appropriate protocol handler."""
        try:
            data = json.loads(message_raw)
        except json.JSONDecodeError as err:
            logger.error("Invalid JSON received over Twilio Media Stream: %s", err)
            return {"status": "error", "message": "Malformed JSON payload"}

        event = data.get("event")
        if not event:
            return {"status": "error", "error": "MISSING_EVENT_FIELD"}

        # Lifecycle checks
        if self.is_stopped:
            return {"status": "error", "error": "STREAM_ALREADY_STOPPED"}

        # Track sequence number if present
        if "sequenceNumber" in data:
            try:
                seq = int(data["sequenceNumber"])
                self.inbound_seq_numbers.append(seq)
                if self.last_inbound_seq != -1 and seq != self.last_inbound_seq + 1:
                    self.sequence_gaps_detected += 1
                self.last_inbound_seq = seq
            except ValueError:
                pass

        if event == "connected":
            return self._handle_connected(data)
        elif event == "start":
            return self._handle_start(data)
        elif event == "media":
            return self._handle_media(data)
        elif event == "dtmf":
            return self._handle_dtmf(data)
        elif event == "mark":
            return self._handle_mark(data)
        elif event == "stop":
            return self._handle_stop(data)
        else:
            return {"status": "ignored", "event": event}

    def _handle_connected(self, data: Dict[str, Any]) -> Dict[str, Any]:
        protocol = data.get("protocol", "Call")
        version = data.get("version", "1.0.0")
        self.is_connected = True
        return {"status": "ok", "event": "connected", "protocol": protocol, "version": version}

    def _handle_start(self, data: Dict[str, Any]) -> Dict[str, Any]:
        if self.is_started:
            return {"status": "error", "error": "DUPLICATE_START_REJECTED"}
        start_data = data.get("start")
        if not isinstance(start_data, dict):
            return {"status": "error", "error": "INVALID_START_PAYLOAD"}
        stream_sid = data.get("streamSid") or start_data.get("streamSid")
        account_sid = start_data.get("accountSid")
        call_sid = start_data.get("callSid")

        # Validation: check account_sid and call_sid association before mutating stream state
        if self.expected_account_sid and account_sid != self.expected_account_sid:
            logger.error("Account SID mismatch: expected %s, got %s", self.expected_account_sid, account_sid)
            return {"status": "error", "error": "ACCOUNT_SID_MISMATCH"}

        if self.expected_call_sid and call_sid != self.expected_call_sid:
            logger.error("Call SID mismatch: expected %s, got %s", self.expected_call_sid, call_sid)
            return {"status": "error", "error": "CALL_SID_MISMATCH"}

        self.stream_sid = stream_sid
        self.account_sid = account_sid
        self.call_sid = call_sid
        self.tracks = start_data.get("tracks", ["inbound"])
        self.custom_parameters = start_data.get("customParameters", {})
        self.is_started = True
        return {
            "status": "ok",
            "event": "start",
            "stream_sid": self.stream_sid,
            "call_sid": self.call_sid,
            "custom_params": self.custom_parameters,
        }

    def _handle_media(self, data: Dict[str, Any]) -> Dict[str, Any]:
        if not self.is_started:
            return {"status": "error", "error": "MEDIA_RECEIVED_BEFORE_START"}

        # Validate stream_sid match
        msg_stream_sid = data.get("streamSid")
        if msg_stream_sid and self.stream_sid and msg_stream_sid != self.stream_sid:
            return {"status": "error", "error": "STREAM_SID_MISMATCH"}

        media_obj = data.get("media", {})
        payload_b64 = media_obj.get("payload", "")
        if not payload_b64:
            return {"status": "ignored", "reason": "empty_payload"}

        # Validate Base64 encoding strictly
        try:
            mulaw_bytes = base64.b64decode(payload_b64, validate=True)
        except Exception as e:
            return {"status": "error", "error": f"INVALID_BASE64_PAYLOAD: {e}"}

        if len(mulaw_bytes) == 0:
            return {"status": "error", "error": "EMPTY_AUDIO_FRAME"}

        if len(mulaw_bytes) > 65536:
            return {"status": "error", "error": "FRAME_SIZE_EXCEEDS_MAX"}

        # Decode mu-law to 16-bit PCM and resample
        pcm8k = MuLawCodec.mulaw_to_pcm16(mulaw_bytes)
        pcm_resampled = AudioResampler.resample_pcm16(pcm8k, in_rate=8000, out_rate=self.target_sample_rate)

        if self.on_audio_frame:
            self.on_audio_frame(pcm_resampled)

        return {
            "status": "ok",
            "event": "media",
            "chunk_size_bytes": len(mulaw_bytes),
            "timestamp": media_obj.get("timestamp"),
            "track": media_obj.get("track"),
        }

    def _handle_dtmf(self, data: Dict[str, Any]) -> Dict[str, Any]:
        dtmf_obj = data.get("dtmf", {})
        digit = dtmf_obj.get("digit", "")
        track = dtmf_obj.get("track", "inbound")

        if self.on_dtmf and digit:
            self.on_dtmf(digit)

        return {"status": "ok", "event": "dtmf", "digit": digit, "track": track}

    def _handle_mark(self, data: Dict[str, Any]) -> Dict[str, Any]:
        mark_obj = data.get("mark", {})
        name = mark_obj.get("name", "")

        if name in self.pending_marks:
            self.pending_marks.remove(name)
        self.acknowledged_marks.append(name)

        if self.on_mark and name:
            self.on_mark(name)

        return {"status": "ok", "event": "mark", "name": name}

    def _handle_stop(self, data: Dict[str, Any]) -> Dict[str, Any]:
        self.is_stopped = True
        self.cleanup()
        if self.on_stop:
            self.on_stop()
        return {"status": "ok", "event": "stop", "call_sid": self.call_sid}

    async def send_media(self, pcm_bytes: bytes, source_rate: Optional[int] = None) -> Optional[str]:
        """Transcodes LiveKit PCM16 to Twilio mu-law Base64 and sends via WebSocket."""
        if not self.stream_sid or self.is_stopped:
            return None

        rate = source_rate or self.target_sample_rate
        pcm8k = AudioResampler.resample_pcm16(pcm_bytes, in_rate=rate, out_rate=8000)
        mulaw_bytes = MuLawCodec.pcm16_to_mulaw(pcm8k)
        b64_payload = base64.b64encode(mulaw_bytes).decode("utf-8")

        payload = json.dumps({
            "event": "media",
            "streamSid": self.stream_sid,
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

    async def send_mark(self, mark_name: str) -> Optional[str]:
        """Sends a mark packet for audio synchronization and queues it for acknowledgment."""
        if not self.stream_sid or self.is_stopped:
            return None

        self.pending_marks.add(mark_name)
        payload = json.dumps({
            "event": "mark",
            "streamSid": self.stream_sid,
            "mark": {
                "name": mark_name
            }
        })

        if self.websocket_sender:
            res = self.websocket_sender(payload)
            if asyncio.iscoroutine(res):
                res = await res
            if res is False or (hasattr(res, "dispatched") and not res.dispatched):
                self.pending_marks.discard(mark_name)
                return None

        return payload

    async def handle_barge_in(self) -> str:
        """Sends a clear frame through active WebSocket and cancels ongoing audio generation."""
        if not self.stream_sid:
            return ""

        # Trigger registered cancellation callbacks
        for cb in self._cancellation_callbacks:
            try:
                cb()
            except Exception as e:
                logger.error("Error executing audio cancellation callback: %s", e)

        clear_payload = json.dumps({
            "event": "clear",
            "streamSid": self.stream_sid
        })

        if self.websocket_sender:
            res = self.websocket_sender(clear_payload)
            if asyncio.iscoroutine(res):
                res = await res
            if res is False or (hasattr(res, "dispatched") and not res.dispatched):
                return ""

        self.barge_in_clears_sent += 1
        self.stale_audio_canceled = True
        return clear_payload

    def cleanup(self) -> None:
        """Frees queues, marks, and state."""
        self.pending_marks.clear()
        self._cancellation_callbacks.clear()
