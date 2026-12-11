"""
Bidirectional Carrier WebSocket <-> LiveKit Agent Media Runtime Bridge.
Phase 3B.2.1 P0.4 Implementation.

Wires Twilio Media Streams and Exotel Voicebot WebSocket handlers end-to-end into:
- LiveKitVoiceAgent (rtc.AudioSource, Silero VAD, VoiceSession, ModelManager, TTS)
- TwilioMediaStreamHandler + bounded TwilioMediaStreamBridge
- ExotelVoiceStreamHandler
with bounded queues, barge-in cancellation & buffer flush, DTMF/mark/stop lifecycle,
strict tenant/session binding, and deterministic teardown on disconnect/cancellation.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import inspect
import json
import logging
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from src.core.config_schema import ConfigurationError, is_strict_environment
from src.core.egress_gate import EgressGateState, EgressSendResult, MediaEgressGate
from src.core.events import VoiceEvent, VoiceEventType
from src.core.livekit_agent import LiveKitVoiceAgent
from src.core.observability import scrub_sensitive_string
from src.speech.base import BaseSTT, BaseTTS
from src.speech.mock_speech import MockSTT, MockTTS
from src.telephony.exotel_stream_handler import ExotelVoiceStreamHandler
from src.telephony.livekit_bridge import TwilioMediaStreamBridge
from src.telephony.sfu_fencing import build_livekit_participant_identity, build_livekit_room_name
from src.telephony.twilio_stream_handler import TwilioMediaStreamHandler

logger = logging.getLogger("nexus.telephony.media_runtime")


DEFAULT_PHONE_DISCLOSURE_MESSAGE = "This call is conducted by artificial intelligence and may be recorded."


class CarrierMediaSessionRunner:
    """
    Per-call bidirectional media orchestrator isolating one carrier call to one
    authenticated `(tenant_id, agent_id, call_sid)` LiveKitVoiceAgent session.
    """

    def __init__(
        self,
        *,
        carrier: str,
        tenant_id: str,
        agent_id: str,
        call_sid: str,
        websocket_sender: Callable[[str], Any],
        model_manager: Optional[Any] = None,
        model_id: Optional[str] = None,
        credential_mode: Optional[str] = None,
        telephony_repo: Optional[Any] = None,
        stt: Optional[BaseSTT] = None,
        tts: Optional[BaseTTS] = None,
        expected_account_sid: Optional[str] = None,
        target_sample_rate: int = 16000,
        max_queue_frames: int = 250,
        strict_mode: Optional[bool] = None,
        system_prompt: Optional[str] = None,
        voice_config: Optional[Dict[str, Any]] = None,
        require_agent_config: bool = False,
        livekit_room_url: Optional[str] = None,
        livekit_room_token: Optional[str] = None,
        reservation_owner_id: Optional[str] = None,
        fencing_generation: Optional[int] = None,
        expected_generation_validator: Optional[Callable[[int], bool]] = None,
        reservation_renewer: Optional[Callable[[], Any]] = None,
        reservation_releaser: Optional[Callable[[], Any]] = None,
        participant_identity: Optional[str] = None,
        livekit_room_name: Optional[str] = None,
        sfu_eviction_coordinator: Optional[Any] = None,
        require_distributed_takeover_safety: Optional[bool] = None,
        heartbeat_interval_sec: float = 15.0,
        renewal_timeout_sec: float = 5.0,
        cleanup_timeout_sec: float = 2.0,
        egress_send_timeout_sec: Optional[float] = 2.0,
        egress_drain_timeout_sec: Optional[float] = None,
        disclosure_message: Optional[str] = None,
        recording_consent_granted: bool = False,
        edge_session_id: Optional[str] = None,
        edge_control_sender: Optional[Callable[[str], Any]] = None,
        handler_override: Optional[Any] = None,
    ):
        env_strict = is_strict_environment()
        if strict_mode is False and env_strict:
            raise ConfigurationError(
                "Cannot downgrade strict_mode=False on CarrierMediaSessionRunner in staging/production."
            )
        self.strict_mode = env_strict or bool(strict_mode)

        clean_carrier = carrier.strip().lower()
        if clean_carrier not in ("twilio", "exotel"):
            raise ValueError(f"Unsupported carrier '{carrier}'. Expected 'twilio' or 'exotel'.")
        if not tenant_id or not tenant_id.strip():
            raise ValueError("Authenticated tenant_id is required for CarrierMediaSessionRunner.")
        if not call_sid or not call_sid.strip():
            raise ValueError("call_sid is required for CarrierMediaSessionRunner.")
        if heartbeat_interval_sec <= 0:
            raise ValueError("heartbeat_interval_sec must be positive.")
        if renewal_timeout_sec <= 0:
            raise ValueError("renewal_timeout_sec must be positive.")
        if cleanup_timeout_sec <= 0:
            raise ValueError("cleanup_timeout_sec must be positive.")
        if egress_drain_timeout_sec is not None and egress_drain_timeout_sec <= 0:
            raise ValueError("egress_drain_timeout_sec must be positive.")

        if require_agent_config or (self.strict_mode and model_manager is not None):
            if not model_id or not str(model_id).strip():
                raise ConfigurationError(
                    f"Authorized non-empty model_id is required for carrier session ({tenant_id}, {agent_id})."
                )
            if not credential_mode or str(credential_mode).strip().upper() not in ("CENTRAL", "TENANT"):
                raise ConfigurationError(
                    f"Explicit credential_mode ('CENTRAL' or 'TENANT') is required for carrier session ({tenant_id}, {agent_id})."
                )

        effective_require_takeover = (
            bool(require_distributed_takeover_safety)
            if require_distributed_takeover_safety is not None
            else (self.strict_mode and bool(livekit_room_url))
        )
        if fencing_generation is not None and (self.strict_mode or effective_require_takeover):
            if not reservation_owner_id or not str(reservation_owner_id).strip():
                raise ConfigurationError(
                    "reservation_owner_id is required when fencing_generation is configured in strict/distributed takeover mode."
                )
            if not participant_identity or not str(participant_identity).strip():
                raise ConfigurationError(
                    "Explicit durable participant_identity is required when fencing_generation is configured in strict/distributed takeover mode."
                )
            if expected_generation_validator is None or not callable(expected_generation_validator):
                raise ConfigurationError(
                    "Authoritative expected_generation_validator callback is required when fencing_generation is configured in strict/distributed takeover mode."
                )
            if effective_require_takeover and sfu_eviction_coordinator is None:
                raise ConfigurationError(
                    "sfu_eviction_coordinator is required when distributed takeover safety is enabled."
                )
        if sfu_eviction_coordinator is not None and self.strict_mode:
            if getattr(sfu_eviction_coordinator, "is_mock", False):
                raise ConfigurationError("Mock SFU eviction coordinator is strictly prohibited in strict runtime mode.")

        self.carrier = clean_carrier
        self.tenant_id = tenant_id.strip()
        self.agent_id = agent_id.strip() if agent_id else "voice-agent"
        self.call_sid = call_sid.strip()
        self._raw_websocket_sender = websocket_sender
        self.websocket_sender = self._guarded_websocket_send
        self.target_sample_rate = target_sample_rate
        self.max_queue_frames = max_queue_frames
        self.model_id = str(model_id).strip() if model_id else None
        self.credential_mode = str(credential_mode).strip().upper() if credential_mode else None
        self.voice_config = dict(voice_config or {})
        self.livekit_room_url = livekit_room_url
        self.livekit_room_token = livekit_room_token
        self.reservation_owner_id = reservation_owner_id
        self.fencing_generation = fencing_generation
        self.sfu_eviction_coordinator = sfu_eviction_coordinator
        self.require_distributed_takeover_safety = effective_require_takeover
        self._reservation_renewer = reservation_renewer
        self._reservation_releaser = reservation_releaser
        self.heartbeat_interval_sec = float(heartbeat_interval_sec)
        self.renewal_timeout_sec = float(renewal_timeout_sec)
        self.default_cleanup_timeout_sec = float(cleanup_timeout_sec)
        self.egress_drain_timeout_sec = float(
            egress_drain_timeout_sec if egress_drain_timeout_sec is not None else cleanup_timeout_sec
        )
        self.cleanup_errors: List[str] = []
        self._initialized_webrtc = False
        self._session_started = False
        self._room_connected = False
        self._tasks_started = False

        if participant_identity and str(participant_identity).strip():
            effective_participant_identity = str(participant_identity).strip()
        elif reservation_owner_id and fencing_generation is not None:
            effective_participant_identity = build_livekit_participant_identity(
                self.tenant_id, self.carrier, self.call_sid, reservation_owner_id, int(fencing_generation)
            )
        else:
            effective_participant_identity = f"{self.carrier}-{self.call_sid}"
        self.participant_identity = effective_participant_identity

        effective_room_name = (
            str(livekit_room_name).strip()
            if livekit_room_name and str(livekit_room_name).strip()
            else build_livekit_room_name(self.tenant_id, self.call_sid)
        )
        self.livekit_room_name = effective_room_name

        self.events: List[VoiceEvent] = []
        self.dtmf_digits: List[str] = []
        self.acknowledged_marks: List[str] = []
        self.inbound_frames_forwarded: int = 0
        self.outbound_frames_sent: int = 0
        self.outbound_dropped_frames: int = 0
        self.is_closing: bool = False
        self.is_closed: bool = False
        self.lease_lost: bool = False
        self.close_reason: Optional[str] = None
        self._media_accepting: bool = True
        self._cleanup_completed: bool = False
        self._cleanup_runs: int = 0
        self._reservation_released: bool = False

        self._state_lock = threading.RLock()
        self._close_lock = asyncio.Lock()
        self.egress_gate = MediaEgressGate(
            carrier=clean_carrier,
            raw_sender=websocket_sender,
            session_active_check=lambda: self._accepts_media_locked(),
            send_timeout_sec=egress_send_timeout_sec,
            drain_timeout_sec=self.egress_drain_timeout_sec,
            fencing_generation=fencing_generation,
            generation_validator=expected_generation_validator,
            strict_mode=self.strict_mode,
            require_generation_validator=effective_require_takeover,
        )
        self._outbound_queue: Deque[Tuple[bytes, int]] = collections.deque(maxlen=max_queue_frames)
        self._outbound_event = asyncio.Event()
        self._inbound_queue: Deque[bytes] = collections.deque(maxlen=max_queue_frames)
        self._inbound_event = asyncio.Event()
        self._stop_heartbeat_event = asyncio.Event()
        self._closed_signal_event = asyncio.Event()
        self._close_done_event = asyncio.Event()
        self._tasks: List[asyncio.Task] = []

        self.bridge: Optional[TwilioMediaStreamBridge] = None
        if self.carrier == "twilio":
            self.bridge = TwilioMediaStreamBridge(
                stream_sid=self.call_sid,
                call_sid=self.call_sid,
                tenant_id=self.tenant_id,
                agent_id=self.agent_id,
                target_sample_rate=self.target_sample_rate,
                max_queue_frames=self.max_queue_frames,
            )

        if self.strict_mode:
            if stt is None or tts is None:
                raise ConfigurationError(
                    "Real STT and TTS engines must be explicitly injected into CarrierMediaSessionRunner in strict mode."
                )
            if isinstance(stt, MockSTT) or isinstance(tts, MockTTS):
                raise ConfigurationError(
                    "MockSTT and MockTTS are strictly prohibited on CarrierMediaSessionRunner in staging/production."
                )
            effective_stt: BaseSTT = stt
            effective_tts: BaseTTS = tts
        else:
            effective_stt = stt or MockSTT()
            effective_tts = tts or MockTTS()

        resolved_disclosure = (
            DEFAULT_PHONE_DISCLOSURE_MESSAGE
            if disclosure_message is None
            else str(disclosure_message)
        ).strip()
        if not resolved_disclosure:
            raise ConfigurationError(
                "Non-empty recording disclosure_message is required for carrier phone sessions."
            )

        self.agent = LiveKitVoiceAgent(
            room_name=self.livekit_room_name,
            participant_identity=self.participant_identity,
            tenant_id=self.tenant_id,
            agent_id=self.agent_id,
            stt=effective_stt,
            tts=effective_tts,
            system_prompt=system_prompt or "You are a helpful voice assistant.",
            disclosure_message=resolved_disclosure,
            sample_rate=self.target_sample_rate,
            on_event=self._record_event,
            model_manager=model_manager,
            model_id=self.model_id,
            credential_mode=self.credential_mode,
            telephony_repo=telephony_repo,
            call_sid=self.call_sid,
            on_agent_audio_chunk=self.enqueue_agent_audio,
            strict_mode=self.strict_mode,
            fencing_generation=self.fencing_generation,
            external_active_check=lambda: self._accepts_media_locked(),
            generation_validator=expected_generation_validator,
            publication_timeout_sec=egress_send_timeout_sec,
            publication_drain_timeout_sec=self.egress_drain_timeout_sec,
        )
        self.agent.session._disclosure_required_before_capture = True
        # Carrier/phone parity for the LiveKit-room inbound path (review M-2):
        # STT requires granted recording consent, like the carrier pump.
        # WebRTC sessions do not set this flag (F-02 preserved).
        self.agent.session._stt_requires_recording_consent = True
        self.agent.session.recording_consent_state = "GRANTED" if recording_consent_granted else "PENDING"
        self.agent.session.recording_suppressed = not bool(recording_consent_granted)
        self._outbound_sending: bool = False
        self._outbound_send_failed: bool = False
        self._edge_session_id: Optional[str] = edge_session_id
        self._edge_control_sender: Optional[Callable[[str], Any]] = edge_control_sender
        self._edge_control_seq: int = 0
        self.agent.session.on_tts_transport_flush = self._flush_disclosure_and_outbound_transport
        # M-1: consent revocation must propagate to CarrierMediaEdge so its
        # gate closes immediately (edge also clears its inbound queue when
        # the synced state is not capture-permitted).
        _prev_on_recording_stop = self.agent.session.on_recording_stop

        async def _on_recording_stop_sync_edge() -> None:
            if _prev_on_recording_stop is not None:
                _res = _prev_on_recording_stop()
                if asyncio.iscoroutine(_res):
                    await _res
            await self.sync_edge_consent_gate()

        self.agent.session.on_recording_stop = _on_recording_stop_sync_edge

        if handler_override is not None:
            # Edge topology (EDGE-GAP-1 D2-A): caller supplies a handler facet
            # backed by the authenticated internal edge channel instead of a
            # direct carrier socket handler.
            self.handler: Any = handler_override
        elif self.carrier == "twilio":
            self.handler: Any = TwilioMediaStreamHandler(
                expected_account_sid=expected_account_sid,
                expected_call_sid=self.call_sid,
                websocket_sender=self.websocket_sender,
                on_audio_frame=self._on_inbound_pcm16,
                on_dtmf=self._on_dtmf,
                on_mark=self._on_mark,
                on_stop=self._on_stop_signal,
                target_sample_rate=self.target_sample_rate,
            )
        else:
            self.handler = ExotelVoiceStreamHandler(
                sample_rate=self.target_sample_rate,
                websocket_sender=self.websocket_sender,
                on_audio_frame=self._on_inbound_pcm16,
                on_dtmf=self._on_dtmf,
                on_stop=self._on_stop_signal,
                expected_call_sid=self.call_sid,
            )

        self.handler.register_cancellation_callback(self._cancel_agent_output_sync)

    def _accepts_media_locked(self) -> bool:
        return self._media_accepting and not self.lease_lost and not self.is_closing and not self.is_closed

    async def _guarded_websocket_send(self, payload: str, *, operation: str = "media") -> EgressSendResult:
        return await self.egress_gate.send(payload, operation=operation)

    async def send_control_payload(self, payload: str) -> EgressSendResult:
        """Routes WebSocket control/ack frames through the same shared MediaEgressGate."""
        return await self.egress_gate.send(payload, operation="control")

    def egress_metrics_snapshot(self) -> Dict[str, Any]:
        """Returns sanitized non-PII diagnostic counters for egress fencing and shutdown."""
        return {
            "carrier": self.carrier,
            "gate_state": self.egress_gate.state.value,
            "close_reason": self.egress_gate.close_reason or self.close_reason,
            "rejected_before_dispatch": self.egress_gate.rejected_before_dispatch_count,
            "admitted": self.egress_gate.admitted_count,
            "dispatched_before_fence": self.egress_gate.dispatched_before_fence_count,
            "handed_to_transport": self.egress_gate.handed_to_transport_count,
            "completed_total": self.egress_gate.completed_total_count,
            "completed_after_fence": self.egress_gate.completed_after_fence_count,
            "cancelled": self.egress_gate.cancelled_count,
            "timed_out": self.egress_gate.timed_out_count,
            "failed": self.egress_gate.failed_count,
            "in_flight_at_shutdown": self.egress_gate.in_flight_at_shutdown_count,
            "in_flight_current": self.egress_gate.in_flight_count,
            "drain_duration_sec": self.egress_gate.drain_duration_sec,
            "cleanup_timed_out": self.egress_gate.cleanup_timed_out,
            "fencing_generation": self.fencing_generation,
            "publication": self.agent.publication_metrics_snapshot(),
        }

    def _begin_shutdown_sync(self, *, reason: str, lease_lost: bool = False) -> None:
        with self._state_lock:
            if lease_lost:
                self.lease_lost = True
            self.is_closing = True
            self.is_closed = True
            self._media_accepting = False
            if self.close_reason is None or (lease_lost and self.close_reason != "RESERVATION_LEASE_LOST"):
                self.close_reason = reason
            eff_reason = self.close_reason or reason
            self.egress_gate.begin_fence(reason=eff_reason)
            self.agent.publication_gate.begin_fence(reason=eff_reason)
            self._inbound_queue.clear()
            self._outbound_queue.clear()
            if self.bridge is not None:
                self.bridge._inbound_queue.clear()
                self.bridge._outbound_queue.clear()
            self.agent.is_connected = False
            self.agent.session._is_active = False
            if self.agent.audio_source is not None:
                self.agent.audio_source.clear_queue()
            if self.agent._speech_task and not self.agent._speech_task.done():
                self.agent._speech_task.cancel()
        self._inbound_event.set()
        self._outbound_event.set()
        self._stop_heartbeat_event.set()
        self._closed_signal_event.set()

    async def wait_for_closure(self) -> None:
        """Waits until the runner enters closing/lease-lost shutdown state."""
        await self._closed_signal_event.wait()

    def _record_event(self, evt: VoiceEvent) -> None:
        self.events.append(evt)
        if evt.event_type == VoiceEventType.BARGE_IN_TRIGGERED:
            with self._state_lock:
                self._outbound_queue.clear()
                if self.bridge is not None:
                    self.bridge._outbound_queue.clear()

    def _inbound_capture_permitted(self) -> bool:
        sess = self.agent.session
        return (
            bool(sess.disclosure_satisfied)
            and sess.recording_consent_state == "GRANTED"
            and not bool(sess.recording_suppressed)
        )

    def _on_inbound_pcm16(self, pcm16_bytes: bytes) -> None:
        if not pcm16_bytes:
            return
        if not self._inbound_capture_permitted():
            return
        with self._state_lock:
            if not self._accepts_media_locked():
                return
            if self.bridge is not None:
                # Keep bounded Twilio bridge inbound queue fed with decoded audio
                if len(self.bridge._inbound_queue) >= self.bridge.max_queue_frames:
                    self.bridge.inbound_dropped_frames += 1
                self.bridge._inbound_queue.append(pcm16_bytes)
            self._inbound_queue.append(pcm16_bytes)
            self._inbound_event.set()

    def _on_dtmf(self, digit: str) -> None:
        with self._state_lock:
            if not self._accepts_media_locked():
                return
        self.dtmf_digits.append(digit)
        self.agent.session.emit_event(VoiceEventType.TRANSCRIPT_PARTIAL, {"dtmf": digit})

    def _on_mark(self, mark_name: str) -> None:
        with self._state_lock:
            if not self._accepts_media_locked():
                return
        self.acknowledged_marks.append(mark_name)

    def _on_stop_signal(self) -> None:
        with self._state_lock:
            self._outbound_queue.clear()

    def _cancel_agent_output_sync(self) -> None:
        with self._state_lock:
            self._outbound_queue.clear()
        if self.agent.audio_source is not None:
            self.agent.audio_source.clear_queue()
        if self.agent._speech_task and not self.agent._speech_task.done():
            self.agent._speech_task.cancel()

    def enqueue_agent_audio(self, pcm_bytes: bytes, source_sample_rate: int = 24000) -> bool:
        """
        Queues LiveKit/TTS PCM audio onto bounded outbound carrier framing queue.

        Returns True only when the frame was queued. Returns False when the
        runner is not accepting media (closing/closed/lease-lost) or when the
        bounded queue is full (frame NOT queued, drop counted), so callers
        such as the disclosure path fail closed instead of counting dropped
        audio as delivered (D.6.3 C-001; review L-1 — no silent eviction).
        """
        if not pcm_bytes:
            return False
        with self._state_lock:
            if not self._accepts_media_locked():
                return False
            if len(self._outbound_queue) >= self.max_queue_frames:
                self.outbound_dropped_frames += 1
                return False
            self._outbound_queue.append((pcm_bytes, source_sample_rate))
            self._outbound_event.set()
            return True

    async def start(self) -> None:
        try:
            if self.sfu_eviction_coordinator is not None and self.fencing_generation is not None:
                await self.sfu_eviction_coordinator.execute_takeover_eviction(
                    tenant_id=self.tenant_id,
                    carrier=self.carrier,
                    call_sid=self.call_sid,
                    owner_id=self.reservation_owner_id or "",
                    expected_generation=int(self.fencing_generation),
                    livekit_room=self.agent.room_name,
                )

            await self.agent.initialize_webrtc_media()
            self._initialized_webrtc = True
            self.agent.is_connected = True

            await self.agent.session.start(defer_disclosure=True)
            self._session_started = True

            if self.livekit_room_url and self.livekit_room_token:
                await self.agent.connect_livekit_room(self.livekit_room_url, self.livekit_room_token)
                self._room_connected = True

            outbound_task = asyncio.create_task(self._outbound_pump_loop(), name=f"media-out-{self.call_sid}")
            self._tasks = [outbound_task]
            if self._reservation_renewer is not None:
                self._tasks.append(asyncio.create_task(self._heartbeat_loop(), name=f"media-hb-{self.call_sid}"))
            self._tasks_started = True

            await self.agent.session.play_disclosure()
            if not self.agent.session.disclosure_satisfied:
                raise RuntimeError("DISCLOSURE_NOT_SATISFIED")
            await self.sync_edge_consent_gate()

            self._tasks.append(asyncio.create_task(self._inbound_pump_loop(), name=f"media-in-{self.call_sid}"))
        except BaseException:
            await self.close(shielded=True, reason="STARTUP_FAILED")
            raise

    @staticmethod
    def _is_renewal_confirmed(result: Any) -> bool:
        if result is True:
            return True
        if isinstance(result, tuple) and len(result) >= 1 and result[0] is True:
            return True
        return False

    async def _invoke_reservation_renewer(self) -> Any:
        assert self._reservation_renewer is not None
        if inspect.iscoroutinefunction(self._reservation_renewer):
            return await asyncio.wait_for(self._reservation_renewer(), timeout=self.renewal_timeout_sec)
        res = await asyncio.wait_for(asyncio.to_thread(self._reservation_renewer), timeout=self.renewal_timeout_sec)
        if inspect.isawaitable(res):
            return await asyncio.wait_for(res, timeout=self.renewal_timeout_sec)
        return res

    async def _handle_lease_loss(self, failure_reason: str) -> None:
        sanitized_reason = scrub_sensitive_string(failure_reason)[:180]
        self._begin_shutdown_sync(reason="RESERVATION_LEASE_LOST", lease_lost=True)
        logger.warning(
            "Stream reservation lease lost or uncertain for %s/%s (%s); terminating session immediately.",
            self.tenant_id,
            self.call_sid,
            sanitized_reason,
        )
        self.agent.session.emit_event(
            VoiceEventType.ERROR,
            {
                "error_code": "RESERVATION_LEASE_LOST",
                "reason": "RESERVATION_LEASE_LOST",
                "detail": sanitized_reason,
                "call_sid": self.call_sid,
                "owner_id": self.reservation_owner_id,
            },
        )
        await self.close(
            shielded=True,
            cleanup_timeout_sec=self.default_cleanup_timeout_sec,
            reason="RESERVATION_LEASE_LOST",
        )

    async def _heartbeat_loop(self) -> None:
        current_task = asyncio.current_task()
        try:
            while not self.is_closed:
                try:
                    await asyncio.wait_for(self._stop_heartbeat_event.wait(), timeout=self.heartbeat_interval_sec)
                    break
                except (asyncio.TimeoutError, TimeoutError):
                    pass

                if self.is_closed or self.lease_lost or self._reservation_renewer is None:
                    break

                try:
                    renewal_result = await self._invoke_reservation_renewer()
                except (asyncio.TimeoutError, TimeoutError):
                    await self._handle_lease_loss("renewal_timeout")
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    await self._handle_lease_loss(f"renewal_exception:{type(exc).__name__}")
                    return

                if not self._is_renewal_confirmed(renewal_result):
                    await self._handle_lease_loss("renewal_rejected_or_unconfirmed")
                    return

                with self._state_lock:
                    if not self._accepts_media_locked():
                        return
        except asyncio.CancelledError:
            pass
        finally:
            if current_task is not None and current_task in self._tasks:
                try:
                    self._tasks.remove(current_task)
                except ValueError:
                    pass

    async def _inbound_pump_loop(self) -> None:
        try:
            while True:
                pcm: Optional[bytes] = None
                with self._state_lock:
                    if not self._accepts_media_locked():
                        break
                    if self._inbound_queue:
                        pcm = self._inbound_queue.popleft()
                    else:
                        self._inbound_event.clear()
                if pcm is None:
                    await self._inbound_event.wait()
                    continue
                with self._state_lock:
                    if not self._accepts_media_locked():
                        break
                if not self._inbound_capture_permitted():
                    continue
                await self.agent.on_track_subscribed(pcm)
                with self._state_lock:
                    if self._accepts_media_locked():
                        self.inbound_frames_forwarded += 1
                    else:
                        break
        except asyncio.CancelledError:
            pass

    async def _outbound_pump_loop(self) -> None:
        try:
            while True:
                item: Optional[Tuple[bytes, int]] = None
                with self._state_lock:
                    if not self._accepts_media_locked():
                        break
                    if self._outbound_queue:
                        item = self._outbound_queue.popleft()
                    else:
                        self._outbound_event.clear()
                if item is None:
                    await self._outbound_event.wait()
                    continue
                pcm, rate = item
                with self._state_lock:
                    if not self._accepts_media_locked():
                        break
                    self._outbound_sending = True
                sent_ok = False
                try:
                    if self.carrier == "twilio":
                        if not self.handler.stream_sid:
                            self.handler.stream_sid = self.call_sid
                        if self.bridge is not None:
                            self.bridge.stream_sid = self.handler.stream_sid
                            payload = self.bridge.format_outbound_agent_audio(pcm, source_sample_rate=rate)
                            send_res = await self._guarded_websocket_send(payload, operation="twilio_media")
                            sent_ok = bool(send_res.dispatched and send_res.completed)
                        else:
                            sent_payload = await self.handler.send_media(pcm, source_rate=rate)
                            sent_ok = sent_payload is not None
                    else:
                        if self.handler.is_stopped:
                            sent_ok = False
                        elif self.handler.is_started:
                            sent_payload = await self.handler.send_media(pcm, source_rate=rate)
                            sent_ok = sent_payload is not None
                        else:
                            # Pre-start disclosure egress on Exotel still routes through MediaEgressGate
                            pcm_exo = pcm
                            if rate != self.target_sample_rate:
                                from src.speech.audio_converter import AudioResampler
                                pcm_exo = AudioResampler.resample_pcm16(
                                    pcm_exo, in_rate=rate, out_rate=self.target_sample_rate
                                )
                            rem = len(pcm_exo) % 320
                            if rem != 0:
                                pcm_exo += b"\x00" * (320 - rem)
                            exo_payload = json.dumps({
                                "event": "media",
                                "media": {"payload": base64.b64encode(pcm_exo).decode("utf-8")},
                            })
                            send_res = await self._guarded_websocket_send(exo_payload, operation="exotel_media")
                            sent_ok = bool(send_res.dispatched and send_res.completed)
                finally:
                    with self._state_lock:
                        self._outbound_sending = False
                        if sent_ok and self._accepts_media_locked():
                            self.outbound_frames_sent += 1
                        elif not sent_ok:
                            self._outbound_send_failed = True
                if not self._accepts_media_locked():
                    break
        except asyncio.CancelledError:
            pass

    async def _flush_disclosure_and_outbound_transport(self) -> bool:
        """Waits for outbound carrier queue drain and confirms no transport errors or drops occurred."""
        if not await self.agent._flush_tts_transport():
            return False
        await self.drain_queues(timeout_sec=self.egress_drain_timeout_sec or 2.0)
        with self._state_lock:
            return bool(
                not self.is_closed
                and not self.lease_lost
                and self.egress_gate.is_open
                and len(self._outbound_queue) == 0
                and not self._outbound_sending
                and self.outbound_dropped_frames == 0
                and not self._outbound_send_failed
            )

    async def sync_edge_consent_gate(self) -> None:
        """Emits an authenticated, monotonically sequenced consent_gate update to CarrierMediaEdge if configured."""
        if self._edge_control_sender is None or not self._edge_session_id:
            return
        self._edge_control_seq += 1
        sess = self.agent.session
        payload = json.dumps({
            "msg_type": "consent_gate",
            # Binding fields (D.6.3 EDGE-CG-01): the authenticated channel
            # already binds tenant/carrier/call/worker/generation via token
            # claims; echoing them lets the receiver fail closed on any
            # frame-level mismatch as defense-in-depth.
            "tenant_id": self.tenant_id,
            "carrier": self.carrier,
            "call_sid": self.call_sid,
            "edge_session_id": self._edge_session_id,
            "generation": int(self.fencing_generation or 0),
            "seq": self._edge_control_seq,
            "disclosure_satisfied": bool(sess.disclosure_satisfied),
            "recording_consent_granted": bool(
                sess.recording_consent_state == "GRANTED" and not sess.recording_suppressed
            ),
        })
        res = self._edge_control_sender(payload)
        if asyncio.iscoroutine(res):
            await res

    async def drain_queues(self, timeout_sec: float = 0.5) -> None:
        """Waits briefly for in-flight inbound/outbound pump queues to flush cleanly."""
        deadline = asyncio.get_running_loop().time() + timeout_sec
        while (
            not self.is_closed
            and not self.lease_lost
            and (self._inbound_queue or self._outbound_queue or self._outbound_sending)
            and asyncio.get_running_loop().time() < deadline
        ):
            await asyncio.sleep(0.01)

    async def trigger_barge_in(self) -> str:
        """Executes full barge-in across LiveKit AudioSource, bridge buffer, and carrier WebSocket."""
        with self._state_lock:
            self._outbound_queue.clear()
            if not self._accepts_media_locked():
                return ""
        await self.agent.handle_user_speech_detected()
        with self._state_lock:
            if not self._accepts_media_locked():
                return ""
        if self.bridge is not None:
            self.bridge.stream_sid = self.handler.stream_sid or self.call_sid
            self.bridge.handle_barge_in()
        return await self.handler.handle_barge_in()

    async def handle_ws_message(self, raw_message: str) -> Dict[str, Any]:
        """Processes incoming carrier WebSocket JSON frame and handles lifecycle/barge-in."""
        with self._state_lock:
            if not self._accepts_media_locked():
                return {
                    "status": "closed",
                    "event": "closed",
                    "error": self.close_reason or "SESSION_CLOSED",
                }
        res = await self.handler.handle_message(raw_message)
        with self._state_lock:
            if not self._accepts_media_locked():
                self._inbound_queue.clear()
                self._outbound_queue.clear()
                return {
                    "status": "closed",
                    "event": "closed",
                    "error": self.close_reason or "SESSION_CLOSED",
                }
        if res.get("event") == "start" and self.bridge is not None:
            self.bridge.stream_sid = self.handler.stream_sid or self.call_sid
        elif res.get("event") == "clear_trigger":
            await self.trigger_barge_in()
        elif res.get("event") == "stop":
            with self._state_lock:
                self._outbound_queue.clear()
        return res

    async def close(
        self,
        *,
        cleanup_timeout_sec: Optional[float] = None,
        shielded: bool = True,
        reason: str = "ROOM_DISCONNECTED",
    ) -> None:
        """
        Idempotently and safely stops tasks, queues, bridge, handler, LiveKit AudioSource,
        VoiceSession, and owner-checked reservation release with bounded timeouts and
        shielded cancellation protection without self-await deadlocks.
        """
        effective_timeout = cleanup_timeout_sec if cleanup_timeout_sec is not None else self.default_cleanup_timeout_sec
        self._begin_shutdown_sync(reason=reason, lease_lost=(reason == "RESERVATION_LEASE_LOST"))
        effective_reason = self.close_reason or reason

        async def _do_cleanup() -> None:
            async with self._close_lock:
                if self._cleanup_completed:
                    return
                self._cleanup_runs += 1
                current_task = asyncio.current_task()
                tasks_to_cancel = [t for t in list(self._tasks) if t is not current_task]
                for task in tasks_to_cancel:
                    if not task.done():
                        task.cancel()
                if tasks_to_cancel:
                    try:
                        await asyncio.wait_for(
                            asyncio.gather(*tasks_to_cancel, return_exceptions=True),
                            timeout=effective_timeout,
                        )
                    except Exception as exc:
                        self.cleanup_errors.append(f"tasks:{type(exc).__name__}")
                self._tasks = [t for t in self._tasks if t is current_task and not t.done()]

                try:
                    await self.egress_gate.close_and_drain(
                        reason=effective_reason,
                        timeout_sec=min(effective_timeout, self.egress_drain_timeout_sec),
                    )
                    if self.egress_gate.cleanup_timed_out:
                        self.cleanup_errors.append("egress.drain:TimeoutError")
                        self.agent.session.emit_event(
                            VoiceEventType.ERROR,
                            {
                                "error_code": "EGRESS_DRAIN_TIMEOUT",
                                "reason": effective_reason,
                                "in_flight_at_shutdown": self.egress_gate.in_flight_at_shutdown_count,
                                "drain_duration_sec": self.egress_gate.drain_duration_sec,
                                "final_state": self.egress_gate.state.value,
                            },
                        )
                except Exception as exc:
                    self.cleanup_errors.append(f"egress.drain:{type(exc).__name__}")

                if self.bridge is not None:
                    try:
                        self.bridge.close()
                    except Exception as exc:
                        self.cleanup_errors.append(f"bridge.close:{type(exc).__name__}")

                if hasattr(self.handler, "cleanup"):
                    try:
                        self.handler.cleanup()
                    except Exception as exc:
                        self.cleanup_errors.append(f"handler.cleanup:{type(exc).__name__}")

                try:
                    await asyncio.wait_for(
                        self.agent.disconnect(reason=effective_reason, cleanup_timeout_sec=effective_timeout),
                        timeout=effective_timeout + 1.0,
                    )
                except Exception as exc:
                    self.cleanup_errors.append(f"agent.disconnect:{type(exc).__name__}")
                if self.agent.cleanup_errors:
                    for err in self.agent.cleanup_errors:
                        self.cleanup_errors.append(scrub_sensitive_string(str(err))[:180])

                if self._reservation_releaser is not None and not self._reservation_released:
                    self._reservation_released = True
                    try:
                        if inspect.iscoroutinefunction(self._reservation_releaser):
                            await asyncio.wait_for(self._reservation_releaser(), timeout=effective_timeout)
                        else:
                            rel_res = await asyncio.wait_for(
                                asyncio.to_thread(self._reservation_releaser),
                                timeout=effective_timeout,
                            )
                            if inspect.isawaitable(rel_res):
                                await asyncio.wait_for(rel_res, timeout=effective_timeout)
                    except Exception as exc:
                        self.cleanup_errors.append(f"reservation.release:{type(exc).__name__}")

                self._cleanup_completed = True
                self._close_done_event.set()

        if shielded:
            import anyio

            with anyio.CancelScope(shield=True):
                await _do_cleanup()
        else:
            await _do_cleanup()
