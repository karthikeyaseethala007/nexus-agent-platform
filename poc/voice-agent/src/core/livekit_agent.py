"""Actual LiveKit Agents voice runtime implementation linking WebRTC audio tracks to VoiceSession."""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from typing import Any, Callable, Dict, Optional

from livekit import api, rtc
from livekit.agents.vad import VADEventType
from livekit.plugins import silero

from src.core.config_schema import ConfigurationError, RuntimeConstructionMode, is_strict_environment
from src.core.egress_gate import EgressGateState, EgressSendResult, MediaEgressGate
from src.core.events import VoiceEvent, VoiceEventType
from src.core.security import VoiceSecurityValidator
from src.core.session import ConversationState, VoiceSession
from src.speech.audio_converter import AudioConverter
from src.speech.base import BaseSTT, BaseTTS
from src.speech.mock_speech import MockSTT, MockTTS
from src.telephony.twilio_stream_handler import AudioResampler


def _unwrap_audio_frame(frame_or_event: Any) -> Optional[Any]:
    """Extracts and validates an underlying rtc.AudioFrame from an AudioFrameEvent or raw frame."""
    if frame_or_event is None:
        return None
    frame = getattr(frame_or_event, "frame", frame_or_event)
    if frame is None:
        return None
    sample_rate = getattr(frame, "sample_rate", None)
    num_channels = getattr(frame, "num_channels", None)
    data = getattr(frame, "data", None)
    if (
        isinstance(sample_rate, bool)
        or not isinstance(sample_rate, int)
        or sample_rate <= 0
        or isinstance(num_channels, bool)
        or not isinstance(num_channels, int)
        or num_channels <= 0
        or data is None
    ):
        return None
    return frame


class LiveKitVoiceAgent:
    """Official LiveKit Agents real-time voice runtime with WebRTC tracks, Silero VAD, and instant barge-in."""

    def __init__(
        self,
        room_name: str,
        participant_identity: str,
        tenant_id: str,
        agent_id: str,
        stt: BaseSTT,
        tts: BaseTTS,
        system_prompt: str = "You are a helpful voice assistant.",
        disclosure_message: str = "This call is conducted by artificial intelligence and may be recorded.",
        max_duration_seconds: int = 900,
        sample_rate: int = 24000,
        on_event: Optional[Callable[[VoiceEvent], None]] = None,
        livekit_url: Optional[str] = None,
        api_key: Optional[str] = None,
        api_secret: Optional[str] = None,
        model_manager: Optional[Any] = None,
        model_id: Optional[str] = None,
        credential_mode: Optional[str] = None,
        telephony_repo: Optional[Any] = None,
        call_sid: Optional[str] = None,
        on_agent_audio_chunk: Optional[Callable[[bytes, int], Any]] = None,
        strict_mode: bool = False,
        fencing_generation: Optional[int] = None,
        external_active_check: Optional[Callable[[], bool]] = None,
        generation_validator: Optional[Callable[[int], bool]] = None,
        publication_timeout_sec: Optional[float] = 2.0,
        publication_drain_timeout_sec: float = 1.0,
        agent_config: Optional[Any] = None,
        mcp_bridge: Optional[Any] = None,
        n8n_bridge: Optional[Any] = None,
        tool_audit_log: Optional[list[Dict[str, Any]]] = None,
        model_repo: Optional[Any] = None,
        session_registry: Optional[Any] = None,
        runtime_mode: RuntimeConstructionMode = RuntimeConstructionMode.TEST_INJECTED,
        worker_id: Optional[str] = None,
        session_ownership_store: Optional[Any] = None,
        claim_assigned_session: bool = False,
        session_id: Optional[str] = None,
    ):
        env_strict = is_strict_environment()
        if strict_mode is False and env_strict:
            raise ConfigurationError("Cannot downgrade strict_mode=False on LiveKitVoiceAgent.")
        if env_strict and runtime_mode == RuntimeConstructionMode.TEST_INJECTED:
            raise ConfigurationError("TEST_INJECTED runtime_mode is prohibited in staging/production environments.")
        effective_strict = env_strict or bool(strict_mode)
        effective_runtime_mode = RuntimeConstructionMode.PRODUCTION if env_strict else runtime_mode
        from src.speech.factory import assert_guarded_speech_engines

        assert_guarded_speech_engines(
            stt=stt,
            tts=tts,
            strict=effective_strict,
            production=(effective_runtime_mode == RuntimeConstructionMode.PRODUCTION),
        )

        effective_ownership_store = session_ownership_store
        if effective_ownership_store is None and model_repo is not None and hasattr(model_repo, "reserve_agent_session"):
            effective_ownership_store = model_repo

        if effective_runtime_mode == RuntimeConstructionMode.PRODUCTION:
            if agent_config is None:
                raise ConfigurationError("PRODUCTION runtime_mode requires authoritative AuthorizedAgentConfig.")
            if model_repo is None or not hasattr(model_repo, "get_agent"):
                raise ConfigurationError("PRODUCTION runtime_mode requires authoritative model_repo.")
            if effective_ownership_store is None or not hasattr(effective_ownership_store, "reserve_agent_session"):
                raise ConfigurationError("PRODUCTION runtime_mode requires PostgreSQL-backed session_ownership_store.")

        clean_tenant = (tenant_id or "").strip()
        clean_agent = (agent_id or "").strip()
        if not clean_tenant or not clean_agent:
            raise ConfigurationError("LiveKitVoiceAgent requires non-empty tenant_id and agent_id.")

        if agent_config is not None:
            if not getattr(agent_config, "enabled", True):
                raise ConfigurationError(f"Agent '{clean_agent}' is disabled.")
            if getattr(agent_config, "tenant_id", clean_tenant) != clean_tenant:
                raise ConfigurationError(
                    f"AgentConfig tenant_id '{getattr(agent_config, 'tenant_id', None)}' mismatches '{clean_tenant}'."
                )
            if getattr(agent_config, "agent_id", clean_agent) != clean_agent:
                raise ConfigurationError(
                    f"AgentConfig agent_id '{getattr(agent_config, 'agent_id', None)}' mismatches '{clean_agent}'."
                )
            if model_id is not None and model_id != getattr(agent_config, "model_id", model_id):
                raise ConfigurationError("Client-supplied model_id cannot override AuthorizedAgentConfig.model_id.")
            if credential_mode is not None and credential_mode != getattr(agent_config, "credential_mode", credential_mode):
                raise ConfigurationError("Client-supplied credential_mode cannot override AuthorizedAgentConfig.credential_mode.")
            model_id = getattr(agent_config, "model_id", model_id)
            credential_mode = getattr(agent_config, "credential_mode", credential_mode)
            system_prompt = getattr(agent_config, "system_prompt", system_prompt)

        self.strict_mode = effective_strict
        self.room_name = room_name
        self.participant_identity = participant_identity
        self.tenant_id = clean_tenant
        self.agent_id = clean_agent
        self.sample_rate = sample_rate
        self.on_event = on_event
        self.livekit_url = livekit_url
        self.api_key = api_key
        self.api_secret = api_secret
        self.on_agent_audio_chunk = on_agent_audio_chunk
        self.fencing_generation = fencing_generation
        self._external_active_check = external_active_check

        self.session = VoiceSession(
            session_id=(session_id or "").strip() or f"{room_name}_{participant_identity}",
            tenant_id=clean_tenant,
            agent_id=clean_agent,
            stt=stt,
            tts=tts,
            system_prompt=system_prompt,
            disclosure_message=disclosure_message,
            max_duration_seconds=max_duration_seconds,
            on_event=on_event,
            model_manager=model_manager,
            model_id=model_id,
            credential_mode=credential_mode,
            telephony_repo=telephony_repo,
            call_sid=call_sid,
            strict_mode=effective_strict,
            agent_config=agent_config,
            mcp_bridge=mcp_bridge,
            n8n_bridge=n8n_bridge,
            tool_audit_log=tool_audit_log,
            model_repo=model_repo,
            session_registry=session_registry,
            runtime_mode=effective_runtime_mode,
            worker_id=worker_id,
            session_ownership_store=effective_ownership_store,
            claim_assigned_session=claim_assigned_session,
            on_tts_audio_chunk=self._deliver_tts_chunk,
            on_tts_transport_flush=self._flush_tts_transport,
        )

        # Official LiveKit WebRTC state
        self.room: rtc.Room = rtc.Room()
        self.audio_source: Optional[rtc.AudioSource] = None
        self.audio_track: Optional[rtc.LocalAudioTrack] = None
        self.vad = None
        self.vad_stream = None
        self.is_connected = False
        self._vad_task: Optional[asyncio.Task] = None
        self._speech_task: Optional[asyncio.Task] = None
        self._remote_audio_stream: Optional[rtc.AudioStream] = None
        self._remote_stream_tasks: list[asyncio.Task] = []
        self._disconnected: bool = False
        self.cleanup_errors: list[str] = []
        self.publication_gate = MediaEgressGate(
            carrier="livekit",
            session_active_check=self._is_publication_session_active,
            send_timeout_sec=publication_timeout_sec,
            drain_timeout_sec=publication_drain_timeout_sec,
            fencing_generation=fencing_generation,
            generation_validator=generation_validator,
            strict_mode=effective_strict,
        )

    def _is_publication_session_active(self) -> bool:
        if self._disconnected or not self.is_connected:
            return False
        if getattr(self.session, "_terminated", False) or getattr(self.session, "_lease_fenced", False):
            return False
        if self._external_active_check is not None:
            try:
                return bool(self._external_active_check())
            except Exception:
                return False
        return True

    def publication_metrics_snapshot(self) -> Dict[str, Any]:
        return {
            "gate_state": self.publication_gate.state.value,
            "close_reason": self.publication_gate.close_reason,
            "fencing_generation": self.fencing_generation,
            "rejected_before_dispatch": self.publication_gate.rejected_before_dispatch_count,
            "admitted": self.publication_gate.admitted_count,
            "handed_to_transport": self.publication_gate.handed_to_transport_count,
            "completed_total": self.publication_gate.completed_total_count,
            "completed_after_fence": self.publication_gate.completed_after_fence_count,
            "cancelled": self.publication_gate.cancelled_count,
            "timed_out": self.publication_gate.timed_out_count,
            "failed": self.publication_gate.failed_count,
            "in_flight_at_shutdown": self.publication_gate.in_flight_at_shutdown_count,
            "in_flight_current": self.publication_gate.in_flight_count,
            "drain_duration_sec": self.publication_gate.drain_duration_sec,
            "cleanup_timed_out": self.publication_gate.cleanup_timed_out,
        }

    async def initialize_webrtc_media(self) -> None:
        """Initializes LiveKit native AudioSource, LocalAudioTrack, and Silero VAD."""
        if not self.audio_source:
            self.audio_source = rtc.AudioSource(sample_rate=self.sample_rate, num_channels=1)
            self.audio_track = rtc.LocalAudioTrack.create_audio_track("agent-audio", self.audio_source)

        if not self.vad:
            try:
                self.vad = silero.VAD.load()
                self.vad_stream = self.vad.stream()
                self._vad_task = asyncio.create_task(self._consume_vad_stream())
            except Exception:
                # In environments where ONNX might not load, VAD falls back to energy threshold
                self.vad = None
                self.vad_stream = None

    async def connect_and_start(
        self,
        url: Optional[str] = None,
        token: Optional[str] = None,
        *,
        defer_disclosure: bool = False,
    ) -> None:
        """Starts voice session, initializes WebRTC media pipelines, and joins LiveKit room if token supplied."""
        try:
            # D.6.3 C-001: media transport must exist BEFORE session.start(),
            # because a non-deferred start plays disclosure audio from inside
            # start(). The previous order started the session first, so the
            # disclosure had no AudioSource/callback transport at all.
            await self.initialize_webrtc_media()
            self.is_connected = True
            await self.session.start(defer_disclosure=defer_disclosure)

            # Connect to real LiveKit SFU if URL and token provided
            target_url = url or self.livekit_url
            if target_url and token:
                await self.connect_livekit_room(target_url, token)
        except BaseException:
            await self.disconnect(reason="STARTUP_FAILED")
            raise

    async def connect_livekit_room(self, target_url: str, token: str) -> None:
        """Connects to LiveKit SFU room and publishes the local audio track through publication fence."""
        if not self.publication_gate.is_open:
            self.publication_gate.begin_fence(reason="STALE_FENCING_GENERATION")
            raise RuntimeError("STALE_FENCING_GENERATION: LiveKit connection blocked for stale or unconfirmed worker.")
        await self.room.connect(target_url, token)
        if not self.publication_gate.is_open:
            self.publication_gate.begin_fence(reason="STALE_FENCING_GENERATION")
            if self.room.isconnected():
                await self.room.disconnect()
            raise RuntimeError("STALE_FENCING_GENERATION: LiveKit room connection aborted after fencing.")
        if self.audio_track and self.publication_gate.is_open:
            pub_res = await self.publication_gate.execute(
                "track_publish",
                lambda: self.room.local_participant.publish_track(self.audio_track),
            )
            if pub_res.rejected_before_dispatch:
                if self.room.isconnected():
                    await self.room.disconnect()
                raise RuntimeError(f"LiveKit track publication rejected: {pub_res.reason}")
        self.room.on("track_subscribed", self._on_track_subscribed_event)
        self.room.on("disconnected", self._on_room_disconnected)

    def _on_track_subscribed_event(
        self, track: rtc.Track, publication: rtc.TrackPublication, participant: rtc.RemoteParticipant
    ) -> None:
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            self._remote_audio_stream = rtc.AudioStream(track)
            self._remote_stream_tasks.append(
                asyncio.create_task(self._consume_remote_audio_stream(self._remote_audio_stream))
            )

    async def _consume_remote_audio_stream(self, stream: rtc.AudioStream) -> None:
        """Streams real WebRTC audio frames into VAD and STT pipeline."""
        try:
            async for frame in stream:
                if not self.is_connected:
                    break
                await self.push_audio_frame(frame)
        except asyncio.CancelledError:
            pass

    def _on_room_disconnected(self, *_args: Any) -> None:
        self.publication_gate.begin_fence(reason="ROOM_DISCONNECTED")
        asyncio.create_task(self.disconnect(reason="ROOM_DISCONNECTED"))

    def _is_disclosure_satisfied(self) -> bool:
        """Fail-closed disclosure gate: missing attribute or exception returns False."""
        try:
            sess = self.session
            return sess is not None and bool(getattr(sess, "disclosure_satisfied", False))
        except Exception:
            return False

    async def push_audio_frame(self, frame_or_event: Any) -> None:
        """Pushes an incoming LiveKit AudioFrameEvent or rtc.AudioFrame through Silero VAD and STT."""
        if not self.is_connected:
            return
        if not self._is_disclosure_satisfied():
            return
        frame = _unwrap_audio_frame(frame_or_event)
        if frame is None:
            return

        # 1. Feed into Silero VAD stream
        if self.vad_stream:
            # Resample to 16kHz for Silero VAD if needed
            if frame.sample_rate != 16000:
                resampled = AudioConverter.resample_livekit_frame(frame, 16000)
                for f in resampled:
                    self.vad_stream.push_frame(f)
            else:
                self.vad_stream.push_frame(frame)

        # 2. Push audio bytes to VoiceSession
        pcm_bytes = AudioConverter.audio_frame_to_bytes(frame)
        await self.session.handle_user_audio_chunk(pcm_bytes)

    async def on_track_subscribed(self, audio_chunk: bytes) -> None:
        """Backward-compatible raw bytes ingestion: converts bytes to AudioFrame and processes."""
        if not self.is_connected:
            return
        frame = AudioConverter.bytes_to_audio_frame(audio_chunk, sample_rate=16000, num_channels=1)
        await self.push_audio_frame(frame)

    async def _consume_vad_stream(self) -> None:
        """Consumes VAD events from Silero VAD stream."""
        if not self.vad_stream:
            return
        try:
            async for event in self.vad_stream:
                if not self.is_connected:
                    break
                event_type = getattr(event, "type", None)
                if event_type == VADEventType.START_OF_SPEECH:
                    await self.handle_user_speech_detected()
                elif event_type == VADEventType.END_OF_SPEECH:
                    await self.session.handle_user_speech_stop()
        except (asyncio.CancelledError, Exception):
            pass

    async def handle_user_speech_detected(self) -> None:
        """Triggered on vocalization: performs instantaneous hardware-level barge-in."""
        # 1. Instant buffer flush at the LiveKit C++/Rust WebRTC AudioSource level (<50ms)
        if self.audio_source:
            self.audio_source.clear_queue()

        # 2. Cancel active speech synthesis task
        if self._speech_task and not self._speech_task.done():
            self._speech_task.cancel()

        # 3. Trigger session barge-in and emit buffer cleared event
        await self.session.handle_user_speech_start()

        # 4. Notify room participants over data channel that barge-in occurred
        await self.publish_sanitized_data_packet({
            "event": "barge_in",
            "timestamp": time.time(),
            "message": "User interrupted. Audio buffer flushed.",
        })

    async def speak_text_to_room(self, text: str) -> None:
        """Streams synthesized speech audio frames directly onto the LiveKit WebRTC audio track."""
        if (
            not self.is_connected
            or not self.audio_source
            or not self.publication_gate.is_open
            or not self._is_disclosure_satisfied()
        ):
            return

        self._speech_task = asyncio.create_task(self._stream_speech_loop(text))
        await self._speech_task

    async def publish_audio_frame(self, frame: rtc.AudioFrame) -> EgressSendResult:
        """Publishes a single LiveKit AudioFrame strictly through the fenced publication_gate."""
        source = self.audio_source
        if source is None:
            return EgressSendResult(
                admitted=False,
                dispatched=False,
                completed=False,
                rejected_before_dispatch=True,
                completed_after_fence=False,
                reason="AUDIO_SOURCE_UNINITIALIZED",
                fencing_generation=self.fencing_generation,
            )
        return await self.publication_gate.execute("audio_capture", lambda: source.capture_frame(frame))

    async def _deliver_tts_chunk(self, chunk: Any) -> None:
        """
        Delivers a synthesized TTS audio chunk through exactly one active transport.

        Transport selection (D.6.3 C-001): when a carrier callback
        (`on_agent_audio_chunk`) is configured it is the sole egress path;
        otherwise the LiveKit `AudioSource` is used. Audio is never duplicated
        across both paths, and a chunk with no configured transport fails
        closed instead of being silently counted as delivered.

        Completion semantics: returning normally means the selected transport
        accepted the frame (`capture_frame` completed via the publication
        gate, or the carrier callback accepted the PCM). It does NOT prove
        remote playback or caller audibility.
        """
        if not chunk.audio_bytes:
            # Empty chunks (e.g. provider final/done markers from Cartesia or
            # ElevenLabs) carry no audio to deliver. Session-level disclosure
            # accounting already guards on non-empty bytes, and _stream_speech_loop
            # passes these markers through; treating them as transport
            # rejections would fail otherwise-clean completed streams.
            return
        use_carrier = self.on_agent_audio_chunk is not None
        use_livekit = not use_carrier and self.audio_source is not None
        if not (use_carrier or use_livekit):
            raise RuntimeError("TTS_TRANSPORT_NOT_CONFIGURED")
        if not self.is_connected or not self.publication_gate.is_open:
            raise RuntimeError("TRANSPORT_NOT_OPEN_FOR_AUDIO")

        pcm_out = chunk.audio_bytes
        out_rate = chunk.sample_rate
        if out_rate != self.sample_rate:
            pcm_out = AudioResampler.resample_pcm16(pcm_out, in_rate=out_rate, out_rate=self.sample_rate)
            out_rate = self.sample_rate

        if use_carrier:
            res = self.on_agent_audio_chunk(pcm_out, out_rate)
            if inspect.isawaitable(res):
                res = await res
            if res is False:
                raise RuntimeError("CARRIER_TRANSPORT_REJECTED_AUDIO")
            return

        frame = AudioConverter.bytes_to_audio_frame(
            pcm_out,
            sample_rate=out_rate,
            num_channels=1,
        )
        cap_res = await self.publish_audio_frame(frame)
        if not cap_res.dispatched or not cap_res.completed or not self.publication_gate.is_open:
            raise RuntimeError(f"LIVEKIT_PUBLICATION_FAILED:{cap_res.reason}")

    async def _flush_tts_transport(self) -> bool:
        """
        Verifies the selected transport remains configured, connected, and open.

        Fails closed (`False`) when no transport is configured, so a flush can
        never certify delivery that had nowhere to go (D.6.3 C-002). This is a
        local transport-acceptance check only — not a remote playback ack.
        """
        if self.on_agent_audio_chunk is None and self.audio_source is None:
            return False
        return bool(self.is_connected and self.publication_gate.is_open)

    async def _stream_speech_loop(self, text: str) -> None:
        """Captures TTS audio chunks into rtc.AudioFrame and queues for WebRTC playout."""
        saw_final_chunk = False
        try:
            async for chunk in self.session.tts.synthesize_stream(text):
                if (
                    not self.is_connected
                    or not self.publication_gate.is_open
                    or not self._is_disclosure_satisfied()
                ):
                    break
                if self.session.state == ConversationState.INTERRUPTED:
                    if self.audio_source:
                        self.audio_source.clear_queue()
                    break
                if getattr(chunk, "is_final", False):
                    saw_final_chunk = True

                await self._deliver_tts_chunk(chunk)

            # Review L-6: only publish the transcript when the stream actually
            # completed with a final chunk; a truncated stream (clean close
            # without done/final) must not make partial speech look complete.
            if saw_final_chunk and self.is_connected and self.publication_gate.is_open:
                # Publish sanitized transcript to participants over room data channel
                redacted_text, _ = VoiceSecurityValidator.redact_pii(text)
                await self.publish_sanitized_data_packet({
                    "event": "transcript",
                    "role": "assistant",
                    "text": redacted_text,
                    "timestamp": time.time(),
                })
        except asyncio.CancelledError:
            if self.audio_source:
                self.audio_source.clear_queue()

    async def publish_sanitized_data_packet(self, payload: Dict[str, Any]) -> EgressSendResult:
        """Publishes control or transcript packets over WebRTC data channel strictly through publication_gate."""
        packet_payload = dict(payload)
        if self.fencing_generation is not None and "fencing_generation" not in packet_payload:
            packet_payload["fencing_generation"] = self.fencing_generation

        async def _do_publish_data() -> None:
            if not self.is_connected or not self.room or not self.room.isconnected():
                raise RuntimeError("LIVEKIT_ROOM_DISCONNECTED")
            packet_bytes = json.dumps(packet_payload).encode("utf-8")
            await self.room.local_participant.publish_data(
                packet_bytes,
                reliable=True,
            )

        return await self.publication_gate.execute("data_publish", _do_publish_data)

    async def simulate_user_utterance(self, text: str) -> None:
        """Injects user speech for test harnesses and simulated turn verification."""
        await self.session.handle_user_speech_start()
        if hasattr(self.session.stt, "inject_transcript"):
            self.session.stt.inject_transcript(text, is_final=True, end_of_turn=True)
        await self.session.handle_user_speech_stop()

    async def disconnect(self, reason: str = "ROOM_DISCONNECTED", cleanup_timeout_sec: float = 2.0) -> None:
        """Idempotently fences publications, disconnects room, cancels tasks, and frees WebRTC media safely."""
        self.publication_gate.begin_fence(reason=reason)
        if self._disconnected:
            await self.publication_gate.close_and_drain(reason=reason, timeout_sec=cleanup_timeout_sec)
            done_evt = getattr(self, "_disconnect_done_event", None)
            if done_evt is not None:
                try:
                    await asyncio.wait_for(done_evt.wait(), timeout=cleanup_timeout_sec)
                except Exception:
                    pass
            return
        self._disconnected = True
        self._disconnect_done_event = asyncio.Event()
        self.is_connected = False

        try:
            if self.audio_source is not None:
                try:
                    self.audio_source.clear_queue()
                except Exception:
                    pass

            current_task = asyncio.current_task()
            tasks_to_cancel = [t for t in [self._vad_task, self._speech_task, *self._remote_stream_tasks] if t and t is not current_task]
            for task in tasks_to_cancel:
                if not task.done():
                    task.cancel()
                    try:
                        await asyncio.wait_for(task, timeout=cleanup_timeout_sec)
                    except (asyncio.CancelledError, TimeoutError, Exception):
                        pass
            self._remote_stream_tasks.clear()

            try:
                await self.publication_gate.close_and_drain(reason=reason, timeout_sec=cleanup_timeout_sec)
                if self.publication_gate.cleanup_timed_out:
                    self.cleanup_errors.append("publication.drain:TimeoutError")
            except Exception as exc:
                self.cleanup_errors.append(f"publication.drain:{type(exc).__name__}")

            # Disconnect room cleanly BEFORE closing AudioSource native handles.
            # When the server initiated disconnect (isconnected() == False), keep `self.room`
            # alive across this teardown and yield briefly so liblivekit_ffi's WebRTC engine
            # finishes tearing down PeerConnection/data channels before AudioSource is dropped.
            was_room_connected = False
            if self.room is not None:
                was_room_connected = bool(self.room.isconnected())
                if was_room_connected:
                    try:
                        await asyncio.wait_for(self.room.disconnect(), timeout=cleanup_timeout_sec)
                    except Exception as exc:
                        self.cleanup_errors.append(f"room.disconnect:{type(exc).__name__}")
                else:
                    await asyncio.sleep(0.05)

            if self._remote_audio_stream is not None:
                try:
                    await asyncio.wait_for(self._remote_audio_stream.aclose(), timeout=cleanup_timeout_sec)
                except Exception:
                    pass
                self._remote_audio_stream = None

            self.audio_track = None

            if self.vad_stream is not None:
                try:
                    await asyncio.wait_for(self.vad_stream.aclose(), timeout=cleanup_timeout_sec)
                except Exception as exc:
                    self.cleanup_errors.append(f"vad_stream.aclose:{type(exc).__name__}")
                self.vad_stream = None

            if self.audio_source is not None:
                try:
                    self.audio_source.clear_queue()
                    await asyncio.wait_for(self.audio_source.aclose(), timeout=cleanup_timeout_sec)
                except Exception as exc:
                    self.cleanup_errors.append(f"audio_source.aclose:{type(exc).__name__}")
                self.audio_source = None

            try:
                await self.session.terminate(reason=reason, cleanup_timeout_sec=cleanup_timeout_sec)
            except Exception as exc:
                self.cleanup_errors.append(f"session.terminate:{type(exc).__name__}")
            if getattr(self.session, "cleanup_errors", None):
                self.cleanup_errors.extend(self.session.cleanup_errors)
        finally:
            self._disconnect_done_event.set()
