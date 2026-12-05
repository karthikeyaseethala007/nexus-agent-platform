"""Local orchestration bridges linking Twilio Media Streams and Exotel SIP to LiveKit runtime."""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import time
import uuid
from typing import Any, Deque, Dict, List, Optional, Tuple

try:
    from livekit import rtc
    LIVEKIT_AVAILABLE = True
except ImportError:
    LIVEKIT_AVAILABLE = False
    rtc = None

from src.telephony.base import (
    CallDirection,
    CallLifecycleEvent,
    CallSessionInfo,
    CallStatus,
    TelephonyErrorCategory,
)
from src.telephony.codecs import AudioResampler, MuLawCodec
from src.telephony.twilio_adapter import TwilioAdapter

logger = logging.getLogger(__name__)


class TwilioMediaStreamBridge:
    """Bidirectional WebSocket bridge connecting Twilio Media Streams to LiveKit audio pipeline.
    
    Responsibilities:
    1. Transcodes Twilio 8kHz G.711 mu-law audio to/from 16kHz/24kHz/48kHz PCM16 for LiveKit.
    2. Constructs livekit.rtc.AudioFrame objects for injection into LiveKit voice rooms.
    3. Handles interruption/barge-in: flushes local queues and emits Twilio 'clear' packet
       to dump PSTN hardware buffer instantly.
    """

    def __init__(
        self,
        stream_sid: str,
        call_sid: str,
        tenant_id: str,
        agent_id: str,
        target_sample_rate: int = 16000,
        max_queue_frames: int = 500,
    ):
        if max_queue_frames <= 0:
            raise ValueError("max_queue_frames must be positive.")
        self.stream_sid = stream_sid
        self.call_sid = call_sid
        self.tenant_id = tenant_id
        self.agent_id = agent_id
        self.target_sample_rate = target_sample_rate
        self.max_queue_frames = max_queue_frames

        self._inbound_queue: Deque[bytes] = collections.deque(maxlen=max_queue_frames)
        self._outbound_queue: Deque[bytes] = collections.deque(maxlen=max_queue_frames)
        self.inbound_dropped_frames = 0
        self.outbound_dropped_frames = 0
        self._barge_in_count = 0
        self._last_barge_in_timestamp: Optional[float] = None
        self._is_active = True

    @property
    def is_active(self) -> bool:
        return self._is_active

    @property
    def barge_in_count(self) -> int:
        return self._barge_in_count

    def handle_inbound_websocket_message(self, message_text: str) -> Optional[Any]:
        """Processes raw WebSocket text message from Twilio Media Streams.
        
        Returns LiveKit rtc.AudioFrame if message was 'media', or None otherwise.
        """
        event_data = TwilioAdapter.parse_media_stream_event(message_text)
        event_type = event_data.get("event")

        if event_type == "media":
            mulaw_chunk = event_data.get("chunk", b"")
            if not mulaw_chunk:
                return None
            return self.process_inbound_mulaw(mulaw_chunk)

        elif event_type == "stop":
            self._is_active = False
            return None

        return None

    def process_inbound_mulaw(self, mulaw_bytes: bytes) -> Optional[Any]:
        """Decodes 8kHz mu-law bytes, resamples to target rate, and constructs rtc.AudioFrame."""
        # 1. 8kHz mu-law -> 8kHz PCM16
        pcm8k = MuLawCodec.mulaw_to_pcm16(mulaw_bytes)

        # 2. Resample 8kHz PCM16 -> target_sample_rate (e.g. 16kHz)
        pcm_target = AudioResampler.resample_pcm16(pcm8k, in_rate=8000, out_rate=self.target_sample_rate)
        if len(self._inbound_queue) >= self.max_queue_frames:
            self.inbound_dropped_frames += 1
        self._inbound_queue.append(pcm_target)

        # 3. Build LiveKit AudioFrame if SDK is available
        if LIVEKIT_AVAILABLE and rtc is not None:
            samples_per_channel = len(pcm_target) // 2
            return rtc.AudioFrame(
                data=pcm_target,
                sample_rate=self.target_sample_rate,
                num_channels=1,
                samples_per_channel=samples_per_channel,
            )
        return pcm_target

    def format_outbound_agent_audio(
        self, pcm_bytes: bytes, source_sample_rate: Optional[int] = None
    ) -> str:
        """Transcodes LiveKit agent PCM16 audio into Twilio G.711 mu-law WebSocket media frame."""
        rate = source_sample_rate or self.target_sample_rate
        # 1. Resample to standard telephony 8kHz PCM16
        pcm8k = AudioResampler.resample_pcm16(pcm_bytes, in_rate=rate, out_rate=8000)

        # 2. Encode to G.711 mu-law
        mulaw_bytes = MuLawCodec.pcm16_to_mulaw(pcm8k)
        if len(self._outbound_queue) >= self.max_queue_frames:
            self.outbound_dropped_frames += 1
        self._outbound_queue.append(mulaw_bytes)

        # 3. Build Twilio Media Streams JSON packet
        return TwilioAdapter.build_media_stream_audio_payload(self.stream_sid, mulaw_bytes)

    def handle_barge_in(self) -> Tuple[str, int]:
        """Clears local outbound buffer and emits Twilio 'clear' frame to flush PSTN hardware buffer.
        
        Returns (clear_json_payload, flushed_chunks_count).
        """
        flushed_count = len(self._outbound_queue)
        self._outbound_queue.clear()
        self._barge_in_count += 1
        self._last_barge_in_timestamp = time.time()

        clear_payload = TwilioAdapter.build_media_stream_clear_payload(self.stream_sid)
        return clear_payload, flushed_count

    def close(self) -> None:
        self._is_active = False
        self._inbound_queue.clear()
        self._outbound_queue.clear()


class ExotelSipBridge:
    """Orchestrates SIP interconnect routing between Exotel telephony and LiveKit SIP Gateway.
    
    CRITICAL ARCHITECTURAL REQUIREMENT:
    Carrier-facing SIP destinations cannot resolve private .internal hostnames.
    A public FQDN or carrier trunk endpoint (e.g. sip.nexus-agent.com:5060) is required.
    """

    def __init__(
        self,
        sip_gateway_domain: str = "sip.nexus-agent.com",
        sip_port: int = 5060,
        allow_internal_hostnames_for_testing: bool = False,
    ):
        if ".internal" in sip_gateway_domain and not allow_internal_hostnames_for_testing:
            raise ValueError(
                f"Invalid SIP destination '{sip_gateway_domain}': Carrier switches cannot route "
                "to private .internal hostnames. A public FQDN is strictly required."
            )
        self.sip_gateway_domain = sip_gateway_domain
        self.sip_port = sip_port
        self._active_sessions: Dict[str, Dict[str, Any]] = {}

    def generate_sip_routing_uri(self, tenant_id: str, call_sid: str) -> str:
        """Generates tenant-scoped SIP target URI for LiveKit SIP Gateway dispatch."""
        return f"sip:{tenant_id}-{call_sid}@{self.sip_gateway_domain}:{self.sip_port}"

    def build_exoml_sip_response(self, session: CallSessionInfo) -> Tuple[str, str]:
        """Generates documented ExoML markup for Exotel SIP trunk dispatch."""
        sip_uri = self.generate_sip_routing_uri(session.tenant_id, session.call_sid)
        self._active_sessions[session.call_sid] = {
            "session": session,
            "sip_uri": sip_uri,
            "leg1_status": "ringing",
            "leg2_status": "initiated",
            "created_at": time.time(),
        }
        exoml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
  <Dial>
    <SIP>{sip_uri}</SIP>
  </Dial>
</Response>"""
        return exoml, "application/xml"

    def build_passthru_sip_response(
        self, session: CallSessionInfo, extra_headers: Optional[Dict[str, str]] = None
    ) -> Dict[str, Any]:
        """Constructs Exotel Passthru routing response redirecting call to LiveKit SIP Gateway."""
        sip_uri = self.generate_sip_routing_uri(session.tenant_id, session.call_sid)
        self._active_sessions[session.call_sid] = {
            "session": session,
            "sip_uri": sip_uri,
            "leg1_status": "ringing",
            "leg2_status": "initiated",
            "created_at": time.time(),
        }

        response = {
            "status": "success",
            "action": "dial_sip",
            "sip_target": sip_uri,
            "call_sid": session.call_sid,
            "tenant_id": session.tenant_id,
            "custom_headers": extra_headers or {
                "X-Nexus-Tenant": session.tenant_id,
                "X-Nexus-Agent": session.agent_id,
                "X-Nexus-CallSid": session.call_sid,
            },
        }
        return response

    def handle_leg_status_update(
        self,
        call_sid: str,
        leg: str,  # "leg1" (customer) or "leg2" (LiveKit SIP)
        status_raw: str,
        tenant_id: str,
    ) -> CallLifecycleEvent:
        """Processes dual-leg status updates and emits normalized CallLifecycleEvent."""
        session_data = self._active_sessions.get(call_sid, {})
        status_key = f"{leg.lower()}_status"
        session_data[status_key] = status_raw

        status_map = {
            "initiated": CallStatus.QUEUED,
            "ringing": CallStatus.RINGING,
            "in-progress": CallStatus.IN_PROGRESS,
            "answered": CallStatus.IN_PROGRESS,
            "completed": CallStatus.COMPLETED,
            "busy": CallStatus.BUSY,
            "no-answer": CallStatus.NO_ANSWER,
            "failed": CallStatus.FAILED,
            "canceled": CallStatus.CANCELED,
        }
        normalized_status = status_map.get(status_raw.lower(), CallStatus.FAILED)

        return CallLifecycleEvent(
            event_id=f"evt_leg_{uuid.uuid4().hex[:12]}",
            call_sid=call_sid,
            carrier="exotel",
            tenant_id=tenant_id,
            status=normalized_status,
            timestamp=time.time(),
            raw_carrier_metadata={
                "leg": leg,
                "leg_status": status_raw,
                "all_legs": {
                    "leg1": session_data.get("leg1_status"),
                    "leg2": session_data.get("leg2_status"),
                },
            },
        )
