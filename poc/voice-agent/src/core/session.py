"""
Voice conversation session state machine, turn detection, ModelManager integration,
durable history/consent persistence, and barge-in management (Phase 3B.2 P0.4).
"""

from __future__ import annotations

import asyncio
import collections
import contextvars
import inspect
import logging
import threading
import time
import uuid
from enum import Enum
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple

from src.core.config_schema import ConfigurationError, RuntimeConstructionMode, is_strict_environment
from src.core.events import VoiceEvent, VoiceEventType
from src.core.security import VoiceSecurityValidator
from src.speech.base import BaseSTT, BaseTTS, STTResult, TTSAudioChunk

logger = logging.getLogger("nexus.voice_session")
_DISCLOSURE_SPEAK_AUTH: contextvars.ContextVar[Optional[Tuple[int, str, int]]] = contextvars.ContextVar(
    "_nexus_disclosure_speak_auth",
    default=None,
)


class ConversationState(str, Enum):
    IDLE = "idle"
    LISTENING = "listening"
    PROCESSING = "processing"
    SPEAKING = "speaking"
    INTERRUPTED = "interrupted"
    TERMINATED = "terminated"


class SessionRegistry:
    """
    Thread-safe runtime registry binding session_id -> (tenant_id, agent_id, state).
    Prevents duplicate active sessions and cross-tenant/cross-agent session ID reuse.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: Dict[str, Tuple[str, str, str]] = {}

    def register_session(self, session_id: str, tenant_id: str, agent_id: str) -> None:
        clean_sid = (session_id or "").strip()
        clean_tenant = (tenant_id or "").strip()
        clean_agent = (agent_id or "").strip()
        if not clean_sid or not clean_tenant or not clean_agent:
            raise ValueError("session_id, tenant_id, and agent_id must be non-empty.")
        with self._lock:
            existing = self._sessions.get(clean_sid)
            if existing is not None:
                ex_tenant, ex_agent, ex_state = existing
                if ex_tenant != clean_tenant or ex_agent != clean_agent:
                    raise PermissionError(
                        f"Session '{clean_sid}' is already bound to tenant '{ex_tenant}' / agent '{ex_agent}'."
                    )
                raise RuntimeError(
                    f"Session '{clean_sid}' already exists in state '{ex_state}' and cannot be restarted."
                )
            self._sessions[clean_sid] = (clean_tenant, clean_agent, "ACTIVE")

    def mark_terminated(self, session_id: str) -> None:
        clean_sid = (session_id or "").strip()
        if not clean_sid:
            return
        with self._lock:
            existing = self._sessions.get(clean_sid)
            if existing is not None:
                self._sessions[clean_sid] = (existing[0], existing[1], "TERMINATED")

    def get_session_binding(self, session_id: str) -> Optional[Tuple[str, str, str]]:
        with self._lock:
            return self._sessions.get((session_id or "").strip())


class VoiceSession:
    """Manages an active voice session with bounded history, ModelManager inference, and real consent controls."""

    def __init__(
        self,
        session_id: str,
        tenant_id: str,
        agent_id: str,
        stt: BaseSTT,
        tts: BaseTTS,
        system_prompt: str = "You are a helpful voice assistant.",
        disclosure_message: str = "This call is conducted by artificial intelligence and may be recorded.",
        max_duration_seconds: int = 900,
        on_event: Optional[Callable[[VoiceEvent], None]] = None,
        model_manager: Optional[Any] = None,
        model_id: Optional[str] = None,
        credential_mode: Optional[str] = None,
        telephony_repo: Optional[Any] = None,
        call_sid: Optional[str] = None,
        recording_consent_granted: bool = False,
        on_recording_stop: Optional[Callable[[], Any]] = None,
        max_history_turns: int = 50,
        max_capture_buffer_frames: int = 250,
        strict_mode: bool = False,
        agent_config: Optional[Any] = None,
        mcp_bridge: Optional[Any] = None,
        n8n_bridge: Optional[Any] = None,
        tool_audit_log: Optional[List[Dict[str, Any]]] = None,
        model_repo: Optional[Any] = None,
        session_registry: Optional[SessionRegistry] = None,
        runtime_mode: RuntimeConstructionMode = RuntimeConstructionMode.TEST_INJECTED,
        worker_id: Optional[str] = None,
        session_ownership_store: Optional[Any] = None,
        lease_ttl_sec: float = 30.0,
        heartbeat_interval_sec: float = 10.0,
        claim_assigned_session: bool = False,
        budget_policy: Optional[Any] = None,
        max_output_tokens: Optional[int] = None,
        stt_checkpoint_interval_sec: float = 2.0,
        on_tts_audio_chunk: Optional[Callable[[TTSAudioChunk], Any]] = None,
        on_tts_transport_flush: Optional[Callable[[], Any]] = None,
    ):
        if is_strict_environment() and runtime_mode == RuntimeConstructionMode.TEST_INJECTED:
            raise ConfigurationError("TEST_INJECTED runtime_mode is prohibited in staging/production environments.")
        effective_runtime_mode = RuntimeConstructionMode.PRODUCTION if is_strict_environment() else runtime_mode

        clean_tenant = (tenant_id or "").strip()
        clean_agent = (agent_id or "").strip()
        if not clean_tenant or not clean_agent:
            raise ValueError("VoiceSession requires non-empty tenant_id and agent_id.")

        effective_ownership_store = session_ownership_store
        if effective_ownership_store is None and model_repo is not None and hasattr(model_repo, "reserve_agent_session"):
            effective_ownership_store = model_repo

        if effective_runtime_mode == RuntimeConstructionMode.PRODUCTION:
            if agent_config is None:
                raise ConfigurationError("PRODUCTION runtime_mode requires authoritative AuthorizedAgentConfig.")
            if model_repo is None or not hasattr(model_repo, "get_agent"):
                raise ConfigurationError("PRODUCTION runtime_mode requires authoritative model_repo.")
            if effective_ownership_store is None or not hasattr(effective_ownership_store, "reserve_agent_session"):
                raise ConfigurationError(
                    "PRODUCTION runtime_mode requires PostgreSQL-backed session_ownership_store."
                )
            if on_tts_audio_chunk is None:
                # D.6.3 C-001/C-002: without a transport sink, generated audio
                # has no egress path and disclosure must never be certified.
                # Production sessions are built by LiveKitVoiceAgent, which
                # always wires _deliver_tts_chunk as the sink.
                raise ConfigurationError(
                    "PRODUCTION runtime_mode requires an on_tts_audio_chunk transport sink."
                )

        if agent_config is not None:
            if not getattr(agent_config, "enabled", True):
                raise PermissionError(f"Agent '{clean_agent}' is disabled and cannot create a VoiceSession.")
            if getattr(agent_config, "tenant_id", clean_tenant) != clean_tenant:
                raise PermissionError(
                    f"AgentConfig tenant_id '{getattr(agent_config, 'tenant_id', None)}' mismatches session tenant '{clean_tenant}'."
                )
            if getattr(agent_config, "agent_id", clean_agent) != clean_agent:
                raise PermissionError(
                    f"AgentConfig agent_id '{getattr(agent_config, 'agent_id', None)}' mismatches session agent '{clean_agent}'."
                )

        self.runtime_mode = effective_runtime_mode
        self.worker_id = (worker_id or "").strip() or f"worker-{uuid.uuid4().hex[:12]}"
        self.session_id = session_id
        self.tenant_id = clean_tenant
        self.agent_id = clean_agent
        self.stt = stt
        self.tts = tts
        self.system_prompt = getattr(agent_config, "system_prompt", system_prompt) if agent_config is not None else system_prompt
        self.disclosure_message = disclosure_message
        self._disclosure_played: bool = False
        self._disclosure_in_progress: bool = False
        self._disclosure_required_before_capture: bool = False
        # Carrier/phone mode only (set by CarrierMediaSessionRunner): STT
        # processing additionally requires granted recording consent, mirroring
        # the carrier pump's _inbound_capture_permitted gate. WebRTC sessions
        # leave this False — that distinction is F-02, preserved pending a
        # maintainer product/compliance decision.
        self._stt_requires_recording_consent: bool = False
        self.max_duration_seconds = max_duration_seconds
        self.budget_policy = budget_policy
        self.max_output_tokens = max_output_tokens
        self.on_event = on_event
        self.model_manager = model_manager
        self.model_id = getattr(agent_config, "model_id", model_id) if agent_config is not None else model_id
        self.credential_mode = getattr(agent_config, "credential_mode", credential_mode) if agent_config is not None else credential_mode
        self.telephony_repo = telephony_repo
        self.call_sid = call_sid or session_id
        self.on_recording_stop = on_recording_stop
        self.agent_config = agent_config
        self.mcp_bridge = mcp_bridge
        self.n8n_bridge = n8n_bridge
        self.model_repo = model_repo
        self.session_registry = session_registry
        self.session_ownership_store = effective_ownership_store
        self._ownership_reserved: bool = False
        self._ownership_generation: int = 1
        self.lease_ttl_sec: float = float(lease_ttl_sec)
        self.heartbeat_interval_sec: float = float(heartbeat_interval_sec)
        self.claim_assigned_session: bool = bool(claim_assigned_session)
        self._lease_fenced: bool = False
        self._lease_renewal_task: Optional[asyncio.Task[Any]] = None
        self.tool_audit_log: List[Dict[str, Any]] = tool_audit_log if tool_audit_log is not None else []
        self.last_tool_results: List[Dict[str, Any]] = []

        self.recording_consent_state: str = "GRANTED" if recording_consent_granted else "NONE"
        self.recording_suppressed: bool = not recording_consent_granted
        self._capture_buffer: Deque[bytes] = collections.deque(maxlen=max_capture_buffer_frames)

        self.state = ConversationState.IDLE
        self.start_time = time.time()
        self.end_time: Optional[float] = None
        self.max_history_turns = max_history_turns
        self.history: List[Dict[str, Any]] = []
        self._stt_task: Optional[asyncio.Task] = None
        self._is_active = False
        self.strict_mode = bool(strict_mode)
        self._stt_initialized: bool = False
        self._tts_initialized: bool = False
        self._terminated: bool = False
        self._in_flight_turn_tasks: Set[asyncio.Task[Any]] = set()
        self._speak_task: Optional[asyncio.Task[Any]] = None
        self._active_disclosure_nonce: Optional[str] = None
        self._turn_counter: int = 0
        self._event_counter: int = 0
        self.cleanup_errors: List[str] = []
        self._pending_stt_usage_summary: Optional[Dict[str, Any]] = None
        self._stt_usage_persisted: bool = False
        self._stt_usage_persist_error: Optional[str] = None
        self._stt_checkpoint_interval_sec: float = max(0.01, float(stt_checkpoint_interval_sec))
        self._last_stt_checkpoint_at: float = 0.0
        self._stt_checkpoint_seq: int = 0
        self._stt_checkpoint_failed: bool = False
        self._stt_checkpoint_in_flight: bool = False
        self.on_tts_audio_chunk: Optional[Callable[[TTSAudioChunk], Any]] = on_tts_audio_chunk
        self.on_tts_transport_flush: Optional[Callable[[], Any]] = on_tts_transport_flush

    def emit_event(self, event_type: VoiceEventType, payload: Optional[Dict[str, Any]] = None) -> None:
        self._event_counter += 1
        evt_payload = payload or {}
        if self.on_event:
            event = VoiceEvent(
                event_type=event_type,
                session_id=self.session_id,
                tenant_id=self.tenant_id,
                payload=evt_payload,
            )
            self.on_event(event)
        if (
            self.model_repo is not None
            and hasattr(self.model_repo, "append_voice_event")
            and event_type not in (VoiceEventType.AUDIO_OUTPUT_CHUNK, VoiceEventType.TRANSCRIPT_PARTIAL)
        ):
            try:
                self.model_repo.append_voice_event(
                    tenant_id=self.tenant_id,
                    agent_id=self.agent_id,
                    session_id=self.session_id,
                    idempotency_key=f"evt-{self._event_counter}-{event_type.value}",
                    event_type=event_type.value,
                    payload=evt_payload,
                )
            except Exception:
                pass

    @property
    def disclosure_satisfied(self) -> bool:
        """True when recording disclosure is not deferred or has completed playback."""
        return not self._disclosure_required_before_capture or self._disclosure_played

    async def play_disclosure(self) -> None:
        """Plays the legal recording disclosure once per session if configured."""
        if self._disclosure_played or self._disclosure_in_progress or self._terminated or not self.disclosure_message:
            return
        self._disclosure_in_progress = True
        nonce = uuid.uuid4().hex
        owner_task = asyncio.current_task()
        self._active_disclosure_nonce = nonce
        token = _DISCLOSURE_SPEAK_AUTH.set((id(self), nonce, id(owner_task) if owner_task is not None else 0))
        try:
            await self.speak(self.disclosure_message)
            if (
                not getattr(self, "_last_speak_completed", False)
                or self._terminated
                or self.state == ConversationState.INTERRUPTED
            ):
                raise RuntimeError("DISCLOSURE_INTERRUPTED_OR_FAILED")
            self._disclosure_played = True
        finally:
            self._active_disclosure_nonce = None
            _DISCLOSURE_SPEAK_AUTH.reset(token)
            self._disclosure_in_progress = False
        self.emit_event(VoiceEventType.CONSENT_DISCLOSURE_PLAYED, {"message": self.disclosure_message})

    async def start(self, *, defer_disclosure: bool = False) -> None:
        """Starts the session, verifying agent ownership/status and rolling back on partial failure."""
        if self._terminated:
            raise RuntimeError(f"Terminated VoiceSession '{self.session_id}' cannot be restarted.")
        if self.agent_config is not None and not getattr(self.agent_config, "enabled", True):
            raise PermissionError(f"Agent '{self.agent_id}' is disabled and cannot start a session.")
        if defer_disclosure and self.disclosure_message:
            self._disclosure_required_before_capture = True

        if self.model_repo is not None:
            from src.core.agent_config import resolve_authorized_agent_config
            fresh_cfg = resolve_authorized_agent_config(
                tenant_id=self.tenant_id,
                agent_id=self.agent_id,
                model_repo=self.model_repo,
                model_manager=self.model_manager,
                strict_mode=self.strict_mode,
            )
            if self.agent_config is None:
                self.agent_config = fresh_cfg

        if self.session_ownership_store is not None:
            reserve_kwargs: Dict[str, Any] = {
                "session_id": self.session_id,
                "tenant_id": self.tenant_id,
                "agent_id": self.agent_id,
                "worker_id": self.worker_id,
                "require_active_agent": (self.runtime_mode == RuntimeConstructionMode.PRODUCTION),
                "lease_ttl_sec": self.lease_ttl_sec,
            }
            if self.claim_assigned_session:
                reserve_kwargs["claim_existing_reserved"] = True
            res = self.session_ownership_store.reserve_agent_session(**reserve_kwargs)
            self._ownership_reserved = True
            self._ownership_generation = int(res.get("fencing_generation", 1))
            if hasattr(self.session_ownership_store, "renew_agent_session_lease"):
                self._lease_renewal_task = asyncio.create_task(self._lease_renewal_loop())

        if self.session_registry is not None:
            self.session_registry.register_session(self.session_id, self.tenant_id, self.agent_id)

        self._is_active = True
        self.state = ConversationState.LISTENING
        try:
            await self.stt.initialize()
            self._stt_initialized = True
            await self.tts.initialize()
            self._tts_initialized = True

            if self.session_ownership_store is not None:
                self.session_ownership_store.activate_agent_session(
                    session_id=self.session_id,
                    tenant_id=self.tenant_id,
                    agent_id=self.agent_id,
                    worker_id=self.worker_id,
                    expected_generation=self._ownership_generation,
                    require_active_agent=(self.runtime_mode == RuntimeConstructionMode.PRODUCTION),
                )

            self.emit_event(VoiceEventType.SESSION_STARTED, {"start_time": self.start_time})

            if not defer_disclosure:
                await self.play_disclosure()

            self._stt_task = asyncio.create_task(self._consume_stt_stream())
        except BaseException:
            await self.terminate(reason="STARTUP_FAILED")
            raise

    async def _lease_renewal_loop(self) -> None:
        """Periodically renews the session lease; fences and terminates session on any failure."""
        try:
            while not self._terminated and not self._lease_fenced:
                await asyncio.sleep(self.heartbeat_interval_sec)
                if self._terminated or self._lease_fenced:
                    break
                try:
                    await asyncio.to_thread(
                        self.session_ownership_store.renew_agent_session_lease,
                        session_id=self.session_id,
                        tenant_id=self.tenant_id,
                        agent_id=self.agent_id,
                        worker_id=self.worker_id,
                        expected_generation=self._ownership_generation,
                        lease_ttl_sec=self.lease_ttl_sec,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._lease_fenced = True
                    self.emit_event(
                        VoiceEventType.ERROR,
                        {
                            "error_code": "SESSION_LEASE_FENCED",
                            "message": f"Session lease renewal failed: {type(exc).__name__}",
                        },
                    )
                    await self.terminate(reason="LEASE_RENEWAL_FAILED")
                    break
        except asyncio.CancelledError:
            pass

    def _append_history(self, entry: Dict[str, Any]) -> None:
        self.history.append(entry)
        if len(self.history) > self.max_history_turns:
            self.history = self.history[-self.max_history_turns:]
        if self.telephony_repo and hasattr(self.telephony_repo, "update_call_session_turn_history"):
            try:
                safe_hist = [
                    {k: v for k, v in msg.items() if k != "reasoning_details"}
                    for msg in self.history
                ]
                self.telephony_repo.update_call_session_turn_history(self.tenant_id, self.call_sid, safe_hist)
            except Exception:
                pass

    async def handle_user_audio_chunk(self, chunk: bytes) -> None:
        """Receives raw audio chunk from WebRTC track or telephony socket with consent + duration checks."""
        if not self._is_active:
            return
        if not self.disclosure_satisfied:
            return

        if time.time() - self.start_time > self.max_duration_seconds:
            await self.terminate(reason="CALL_DURATION_EXCEEDED")
            return

        consent_granted = self.recording_consent_state == "GRANTED" and not self.recording_suppressed
        if consent_granted:
            self._capture_buffer.append(chunk)

        if self._stt_requires_recording_consent and not consent_granted:
            # Carrier/phone parity (review M-2): the LiveKit-room inbound path
            # must not feed STT/transcription while recording consent is
            # pending/revoked, matching the carrier pump gate. WebRTC mode
            # (_stt_requires_recording_consent=False) is unchanged (F-02).
            return

        try:
            await self.stt.push_audio(chunk)
        except asyncio.CancelledError:
            raise
        except Exception:
            await self._maybe_checkpoint_stt_usage(force=True)
            raise
        await self._maybe_checkpoint_stt_usage(force=False)

    async def handle_user_speech_start(self) -> None:
        self.emit_event(VoiceEventType.USER_SPEECH_START)
        if self.state == ConversationState.SPEAKING or (self._speak_task and not self._speak_task.done()):
            self.state = ConversationState.INTERRUPTED
            if self._speak_task and not self._speak_task.done():
                self._speak_task.cancel()
            await self.tts.interrupt()
            self.emit_event(VoiceEventType.BARGE_IN_TRIGGERED)
            self.emit_event(VoiceEventType.BUFFER_CLEARED)
        else:
            self.state = ConversationState.LISTENING

    async def handle_user_speech_stop(self) -> None:
        self.emit_event(VoiceEventType.USER_SPEECH_STOP)

    async def revoke_recording_consent(self, provenance: str = "VERBAL_CALLER_REVOCATION") -> None:
        """Stops capture immediately, purges buffered audio, and persists consent/erasure state."""
        self.recording_consent_state = "REVOKED"
        self.recording_suppressed = True
        self._capture_buffer.clear()
        if self.on_recording_stop is not None:
            res = self.on_recording_stop()
            if asyncio.iscoroutine(res):
                await res
        if self.telephony_repo and hasattr(self.telephony_repo, "update_call_session_consent"):
            self.telephony_repo.update_call_session_consent(
                tenant_id=self.tenant_id,
                call_sid=self.call_sid,
                consent_state="REVOKED",
                provenance=provenance,
                recording_suppressed=True,
                erasure_requested_at=time.time(),
            )
        self.emit_event(
            VoiceEventType.CONSENT_REVOKED,
            {"recording_suppressed": True, "provenance": provenance},
        )

    async def _consume_stt_stream(self) -> None:
        try:
            async for result in self.stt.stream_results():
                if not self._is_active:
                    break
                if not self.disclosure_satisfied:
                    continue
                if result.is_final:
                    redacted_text, pii_detected = VoiceSecurityValidator.redact_pii(result.text)
                    if pii_detected:
                        self.emit_event(VoiceEventType.PII_REDACTED, {"items": pii_detected})
                    self.emit_event(
                        VoiceEventType.TRANSCRIPT_FINAL,
                        {
                            "text": redacted_text,
                            "confidence": result.confidence,
                            "end_of_turn": result.end_of_turn,
                        },
                    )
                    if result.end_of_turn:
                        self.state = ConversationState.PROCESSING
                        await self.process_user_turn(redacted_text)
                    else:
                        self._append_history({"role": "user", "content": redacted_text})
                else:
                    redacted_partial, _ = VoiceSecurityValidator.redact_pii(result.text)
                    self.emit_event(VoiceEventType.TRANSCRIPT_PARTIAL, {"text": redacted_partial})
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self.emit_event(
                VoiceEventType.ERROR,
                {"error_code": "STT_PROVIDER_ERROR", "message": f"STT stream error: {type(exc).__name__}"},
            )

    async def process_user_turn(self, user_text: str, *, turn_idempotency_key: Optional[str] = None) -> None:
        """
        Routes user turn through ModelManager (no hardcoded scripted PoC replies)
        while enforcing recording consent revocation and graceful disconnects.
        """
        if self._terminated or self._lease_fenced or not self.disclosure_satisfied:
            return
        if (
            self._ownership_reserved
            and self.session_ownership_store is not None
            and hasattr(self.session_ownership_store, "verify_agent_session_ownership")
        ):
            still_owner = self.session_ownership_store.verify_agent_session_ownership(
                session_id=self.session_id,
                tenant_id=self.tenant_id,
                agent_id=self.agent_id,
                worker_id=self.worker_id,
                expected_generation=self._ownership_generation,
            )
            if not still_owner:
                self._lease_fenced = True
                self.emit_event(
                    VoiceEventType.ERROR,
                    {"error_code": "SESSION_OWNERSHIP_REVOKED", "message": "Session ownership terminated or fenced."},
                )
                await self.terminate(reason="OWNERSHIP_REVOKED")
                return
        current_task = asyncio.current_task()
        if current_task is not None:
            self._in_flight_turn_tasks.add(current_task)
        try:
            await self._process_user_turn_inner(user_text, turn_idempotency_key=turn_idempotency_key)
        finally:
            if current_task is not None:
                self._in_flight_turn_tasks.discard(current_task)

    async def _process_user_turn_inner(self, user_text: str, *, turn_idempotency_key: Optional[str] = None) -> None:
        user_redacted, _ = VoiceSecurityValidator.redact_pii(user_text)
        user_lower = user_redacted.lower()
        if "stop recording" in user_lower or "do not record" in user_lower:
            await self.revoke_recording_consent(provenance="VERBAL_CALLER_REVOCATION")
            await self.speak("Understood. Recording has been stopped and your audio will not be retained.")
            return

        if "bye" in user_lower or "hang up" in user_lower or "goodbye" in user_lower:
            await self.speak("Thank you for calling. Goodbye.")
            await self.terminate(reason="USER_DISCONNECT")
            return

        if self.model_repo is not None:
            try:
                from src.core.agent_config import AgentConfigurationError, resolve_authorized_agent_config
                latest_cfg = resolve_authorized_agent_config(
                    tenant_id=self.tenant_id,
                    agent_id=self.agent_id,
                    model_repo=self.model_repo,
                    model_manager=self.model_manager,
                    strict_mode=self.strict_mode,
                )
            except Exception as exc:
                self.emit_event(
                    VoiceEventType.ERROR,
                    {"error_code": "AGENT_REVOKED", "message": f"Agent authorization revoked: {type(exc).__name__}"},
                )
                await self.terminate(reason="AGENT_REVOKED")
                return
            if self.agent_config is not None:
                # Active-session policy updates may tighten or remove permissions, never silently weaken approval
                from dataclasses import replace
                merged_tools = self.agent_config.enabled_tools
                if latest_cfg.enabled_tools is not None:
                    if merged_tools is None:
                        merged_tools = latest_cfg.enabled_tools
                    else:
                        latest_set = set(latest_cfg.enabled_tools)
                        merged_tools = tuple(t for t in merged_tools if t in latest_set)
                merged_policies = dict(latest_cfg.n8n_workflow_policies)
                for wf_id, old_pol in (self.agent_config.n8n_workflow_policies or {}).items():
                    if wf_id in merged_policies and old_pol.requires_human_approval and not merged_policies[wf_id].requires_human_approval:
                        merged_policies[wf_id] = replace(merged_policies[wf_id], requires_human_approval=True)
                self.agent_config = replace(
                    latest_cfg,
                    enabled_tools=merged_tools,
                    n8n_workflow_policies=merged_policies,
                )

        if not self.history or self.history[-1].get("content") != user_redacted:
            self._append_history({"role": "user", "content": user_redacted})

        if self.model_manager is None:
            self.emit_event(
                VoiceEventType.ERROR,
                {"error_code": "MODEL_MANAGER_UNCONFIGURED", "message": "No ModelManager configured for voice session."},
            )
            return

        if self.strict_mode and (not self.model_id or not str(self.model_id).strip() or not self.credential_mode):
            self.emit_event(
                VoiceEventType.ERROR,
                {"error_code": "AGENT_CONFIG_INCOMPLETE", "message": "Explicit model_id and credential_mode are required."},
            )
            return

        from src.core.model_manager import ChatRequest, ToolDefinition
        self._turn_counter += 1
        turn_key = turn_idempotency_key or f"turn-{self._turn_counter}"
        messages: List[Dict[str, Any]] = [{"role": "system", "content": self.system_prompt}]
        messages.extend(self.history)
        if not self.history or self.history[-1].get("content") != user_redacted:
            self._append_history({"role": "user", "content": user_redacted})
            messages.append({"role": "user", "content": user_redacted})
            if self.model_repo is not None and hasattr(self.model_repo, "append_voice_turn"):
                try:
                    self.model_repo.append_voice_turn(
                        tenant_id=self.tenant_id,
                        agent_id=self.agent_id,
                        session_id=self.session_id,
                        idempotency_key=f"{turn_key}:user",
                        role="user",
                        content=user_redacted,
                    )
                except Exception:
                    pass

        tool_defs: List[ToolDefinition] = []
        if self.agent_config is not None and self.mcp_bridge is not None:
            reg = getattr(self.mcp_bridge, "registry", None)
            allowed = getattr(self.agent_config, "enabled_tools", None)
            if reg is not None and allowed:
                discovered = await reg.discover_tools(
                    tenant_id=self.tenant_id,
                    allowed_tools=allowed,
                    server_ids=getattr(self.agent_config, "mcp_servers", None) or None,
                )
                for item in discovered:
                    m = item.get("manifest", item)
                    tool_defs.append(
                        ToolDefinition(
                            name=item["name"],
                            description=m.get("description", ""),
                            parameters=m.get("input_schema", {"type": "object", "properties": {}}),
                        )
                    )

        try:
            req_kwargs: Dict[str, Any] = {
                "messages": messages,
                "model_id": self.model_id,
                "tenant_id": self.tenant_id,
                "agent_id": self.agent_id,
                "credential_mode": self.credential_mode,
                "tools": tool_defs,
                "is_voice": True,
                "session_id": self.session_id,
            }
            if self.budget_policy is not None:
                req_kwargs["budget_policy"] = self.budget_policy
            if self.max_output_tokens is not None:
                req_kwargs["max_tokens"] = int(self.max_output_tokens)
            req = ChatRequest(**req_kwargs)
            response = await self.model_manager.execute_chat_with_fallback(req)
            if self._terminated or self._lease_fenced:
                return

            # Execute any model-requested tool calls through server-side authorized runtime
            self.last_tool_results = []
            if getattr(response, "tool_calls", None):
                if self.agent_config is None:
                    self.emit_event(
                        VoiceEventType.ERROR,
                        {"error_code": "TOOL_AUTH_UNCONFIGURED", "message": "AgentConfig required for tool calls."},
                    )
                else:
                    for tc in response.tool_calls:
                        t_res = await self.model_manager.execute_authorized_tool_call(
                            agent_config=self.agent_config,
                            session_id=self.session_id,
                            tool_call=tc,
                            mcp_bridge=self.mcp_bridge,
                            n8n_bridge=self.n8n_bridge,
                            audit_sink=self.tool_audit_log,
                            strict_mode=self.strict_mode,
                        )
                        self.last_tool_results.append(t_res)
                        if self.model_repo is not None and hasattr(self.model_repo, "append_voice_turn"):
                            try:
                                self.model_repo.append_voice_turn(
                                    tenant_id=self.tenant_id,
                                    agent_id=self.agent_id,
                                    session_id=self.session_id,
                                    idempotency_key=f"{turn_key}:tool:{tc.id}",
                                    role="tool",
                                    content=f"tool:{tc.name}",
                                    tool_execution_id=tc.id,
                                    tool_result=t_res,
                                )
                            except Exception:
                                pass

            reply = response.content or ""
            assistant_entry: Dict[str, Any] = {"role": "assistant", "content": reply}
            if getattr(response, "reasoning_details", None) is not None:
                assistant_entry["reasoning_details"] = response.reasoning_details
            if reply:
                await self.speak(
                    reply,
                    reasoning_details=assistant_entry.get("reasoning_details"),
                    idempotency_key=f"{turn_key}:assistant",
                )
        except Exception as exc:
            self.emit_event(
                VoiceEventType.ERROR,
                {"error_code": "LLM_PROVIDER_ERROR", "message": f"Inference failed: {type(exc).__name__}"},
            )

    async def speak(
        self,
        text: str,
        reasoning_details: Optional[Any] = None,
        *,
        idempotency_key: Optional[str] = None,
    ) -> None:
        """Synthesizes text into streaming audio chunks, with interruption and error handling."""
        self._last_speak_completed = False
        auth_ctx = _DISCLOSURE_SPEAK_AUTH.get()
        owner_task = asyncio.current_task()
        authorized_disclosure = (
            self._disclosure_in_progress
            and self._active_disclosure_nonce is not None
            and auth_ctx == (id(self), self._active_disclosure_nonce, id(owner_task) if owner_task is not None else 0)
        )
        if self._terminated or self._lease_fenced or not (self.disclosure_satisfied or authorized_disclosure):
            return
        if (
            self._ownership_reserved
            and self.session_ownership_store is not None
            and hasattr(self.session_ownership_store, "verify_agent_session_ownership")
        ):
            still_owner = self.session_ownership_store.verify_agent_session_ownership(
                session_id=self.session_id,
                tenant_id=self.tenant_id,
                agent_id=self.agent_id,
                worker_id=self.worker_id,
                expected_generation=self._ownership_generation,
            )
            if not still_owner:
                self._lease_fenced = True
                self.emit_event(
                    VoiceEventType.ERROR,
                    {"error_code": "SESSION_OWNERSHIP_REVOKED", "message": "Session ownership terminated or fenced."},
                )
                await self.terminate(reason="OWNERSHIP_REVOKED")
                return
        self.state = ConversationState.SPEAKING
        if not (self._disclosure_in_progress and self._disclosure_required_before_capture):
            entry: Dict[str, Any] = {"role": "assistant", "content": text}
            if reasoning_details is not None:
                entry["reasoning_details"] = reasoning_details
            self._append_history(entry)
            if self.model_repo is not None and hasattr(self.model_repo, "append_voice_turn"):
                try:
                    self.model_repo.append_voice_turn(
                        tenant_id=self.tenant_id,
                        agent_id=self.agent_id,
                        session_id=self.session_id,
                        idempotency_key=idempotency_key or f"assistant-{self._turn_counter}-{len(self.history)}",
                        role="assistant",
                        content=text,
                    )
                except Exception:
                    pass

        emitted_audio_bytes = 0
        transport_delivered_bytes = 0
        saw_final_chunk = False

        async def _run_tts() -> None:
            nonlocal emitted_audio_bytes, transport_delivered_bytes, saw_final_chunk
            async for chunk in self.tts.synthesize_stream(text):
                if self.state == ConversationState.INTERRUPTED or self._terminated:
                    break
                chunk_bytes = chunk.audio_bytes or b""
                emitted_audio_bytes += len(chunk_bytes)
                if getattr(chunk, "is_final", False):
                    saw_final_chunk = True
                self.emit_event(
                    VoiceEventType.AUDIO_OUTPUT_CHUNK,
                    {"size_bytes": len(chunk_bytes), "is_final": bool(getattr(chunk, "is_final", False))},
                )
                if self.on_tts_audio_chunk is not None and len(chunk_bytes) > 0:
                    sink_res = self.on_tts_audio_chunk(chunk)
                    if inspect.isawaitable(sink_res):
                        sink_res = await sink_res
                    if sink_res is False:
                        # D.6.3 C-001: a sink rejection is a transport failure,
                        # never counted as delivered audio.
                        raise RuntimeError("TTS_TRANSPORT_SINK_REJECTED")
                    transport_delivered_bytes += len(chunk_bytes)

        self._speak_task = asyncio.create_task(_run_tts())
        try:
            await self._speak_task
            stream_ok = (
                self.state != ConversationState.INTERRUPTED
                and not self._terminated
                and emitted_audio_bytes > 0
                and saw_final_chunk
                and (self.on_tts_audio_chunk is None or transport_delivered_bytes > 0)
            )
            if stream_ok and self.on_tts_transport_flush is not None:
                flush_res = self.on_tts_transport_flush()
                if inspect.isawaitable(flush_res):
                    flush_res = await flush_res
                if flush_res is False:
                    stream_ok = False
            if stream_ok:
                self._last_speak_completed = True
        except asyncio.CancelledError:
            if self._speak_task and not self._speak_task.done():
                self._speak_task.cancel()
                try:
                    await self._speak_task
                except (asyncio.CancelledError, Exception):
                    pass
            try:
                await self.tts.interrupt()
            except Exception:
                pass
            cur = asyncio.current_task()
            if (cur is not None and cur.cancelling() > 0) or self.state != ConversationState.INTERRUPTED:
                raise
        except Exception as exc:
            self.emit_event(
                VoiceEventType.ERROR,
                {"error_code": "TTS_PROVIDER_ERROR", "message": f"TTS synthesis failed: {type(exc).__name__}"},
            )
        finally:
            self._speak_task = None
            if self.state not in (ConversationState.INTERRUPTED, ConversationState.TERMINATED):
                self.state = ConversationState.LISTENING

    def _capture_stt_usage_summary(self, *, termination_reason: str) -> None:
        """Captures an allowlisted STT usage snapshot before closing or discarding the STT adapter."""
        if self._pending_stt_usage_summary is not None:
            return
        usage_fn = getattr(self.stt, "usage_snapshot", None)
        if not callable(usage_fn):
            return
        try:
            raw = usage_fn()
        except Exception as exc:
            err_tag = f"stt.usage_snapshot:{type(exc).__name__}"
            logger.error("Failed to capture STT usage snapshot for session '%s': %s", self.session_id, type(exc).__name__)
            self._stt_usage_persist_error = err_tag
            self.cleanup_errors.append(err_tag)
            if self.on_event:
                self.on_event(
                    VoiceEvent(
                        event_type=VoiceEventType.ERROR,
                        session_id=self.session_id,
                        tenant_id=self.tenant_id,
                        payload={"error_code": "STT_USAGE_CAPTURE_FAILED", "message": err_tag},
                    )
                )
            return
        if not isinstance(raw, dict):
            err_tag = "stt.usage_snapshot:InvalidSnapshotType"
            logger.error("Invalid STT usage snapshot type for session '%s'", self.session_id)
            self._stt_usage_persist_error = err_tag
            self.cleanup_errors.append(err_tag)
            return

        # Explicit allowlist prevents transcripts, audio bytes, or credentials from entering usage telemetry.
        provider_val = str(raw.get("provider") or type(self.stt).__name__).strip()
        confirmed_bytes = int(raw["confirmed_audio_bytes"]) if raw.get("confirmed_audio_bytes") is not None else (
            int(raw["total_audio_bytes"]) if raw.get("total_audio_bytes") is not None else 0
        )
        ambiguous_bytes = int(raw["ambiguous_audio_bytes"]) if raw.get("ambiguous_audio_bytes") is not None else 0
        attempted_bytes = int(raw["attempted_audio_bytes"]) if raw.get("attempted_audio_bytes") is not None else (
            confirmed_bytes + ambiguous_bytes
        )
        checkpoint_failures = [e for e in self.cleanup_errors if e.startswith("stt.checkpoint:")]
        reconciliation_status = (
            "AMBIGUOUS_PENDING_RECONCILIATION"
            if (ambiguous_bytes > 0 or self._stt_checkpoint_failed or checkpoint_failures)
            else "CONFIRMED"
        )
        summary: Dict[str, Any] = {
            "provider": provider_val,
            "total_audio_bytes": int(raw["total_audio_bytes"]) if raw.get("total_audio_bytes") is not None else attempted_bytes,
            "confirmed_audio_bytes": confirmed_bytes,
            "confirmed_audio_duration_sec": float(raw["confirmed_audio_duration_sec"]) if raw.get("confirmed_audio_duration_sec") is not None else (
                float(raw["audio_duration_sec"]) if raw.get("audio_duration_sec") is not None else 0.0
            ),
            "attempted_audio_bytes": attempted_bytes,
            "ambiguous_audio_bytes": ambiguous_bytes,
            "ambiguous_audio_duration_sec": float(raw["ambiguous_audio_duration_sec"]) if raw.get("ambiguous_audio_duration_sec") is not None else 0.0,
            "failed_untransmitted_bytes": int(raw["failed_untransmitted_bytes"]) if raw.get("failed_untransmitted_bytes") is not None else 0,
            "audio_duration_sec": float(raw["audio_duration_sec"]) if raw.get("audio_duration_sec") is not None else None,
            "session_elapsed_sec": float(raw["session_elapsed_sec"]) if raw.get("session_elapsed_sec") is not None else None,
            "max_audio_duration_sec": float(raw["max_audio_duration_sec"]) if raw.get("max_audio_duration_sec") is not None else None,
            "max_session_duration_sec": float(raw["max_session_duration_sec"]) if raw.get("max_session_duration_sec") is not None else None,
            "limit_reached": bool(raw.get("limit_reached", False)),
            "last_failure_reason": str(raw["last_failure_reason"])[:256] if raw.get("last_failure_reason") is not None else None,
            "transmission_accounting_status": str(raw.get("transmission_accounting_status") or ("AMBIGUOUS" if ambiguous_bytes > 0 else "CONFIRMED")),
            "final_checkpoint_sequence": self._stt_checkpoint_seq,
            "reconciliation_status": reconciliation_status,
            "checkpoint_failures": checkpoint_failures,
            "termination_reason": str(termination_reason),
        }
        self._pending_stt_usage_summary = summary

    async def _maybe_checkpoint_stt_usage(self, *, force: bool = False) -> None:
        """Persists a bounded incremental STT usage checkpoint under fencing and ownership checks."""
        if self._terminated or self._lease_fenced or not self.disclosure_satisfied:
            return
        usage_fn = getattr(self.stt, "usage_snapshot", None)
        if not callable(usage_fn):
            return
        if self.model_repo is None or not hasattr(self.model_repo, "append_voice_event"):
            return
        now_mono = time.monotonic()
        if not force and self._last_stt_checkpoint_at > 0.0 and (now_mono - self._last_stt_checkpoint_at) < self._stt_checkpoint_interval_sec:
            return
        if self._stt_checkpoint_in_flight:
            return

        self._stt_checkpoint_in_flight = True
        try:
            # Stale workers must not append checkpoints after losing ownership or fencing generation.
            if (
                self._ownership_reserved
                and self.session_ownership_store is not None
                and hasattr(self.session_ownership_store, "verify_agent_session_ownership")
            ):
                still_owner = await asyncio.to_thread(
                    self.session_ownership_store.verify_agent_session_ownership,
                    session_id=self.session_id,
                    tenant_id=self.tenant_id,
                    agent_id=self.agent_id,
                    worker_id=self.worker_id,
                    expected_generation=self._ownership_generation,
                )
                if not still_owner:
                    self._lease_fenced = True
                    self.emit_event(
                        VoiceEventType.ERROR,
                        {"error_code": "SESSION_OWNERSHIP_REVOKED", "message": "Checkpoint rejected: stale session ownership."},
                    )
                    await self.terminate(reason="OWNERSHIP_REVOKED")
                    return

            raw = usage_fn()
            if not isinstance(raw, dict):
                return
            provider_val = str(raw.get("provider") or type(self.stt).__name__).strip()
            next_seq_fn = getattr(self.stt, "next_checkpoint_sequence", None)
            seq = int(next_seq_fn()) if callable(next_seq_fn) else (self._stt_checkpoint_seq + 1)
            self._stt_checkpoint_seq = seq
            confirmed_bytes = int(raw.get("confirmed_audio_bytes") or 0)
            confirmed_sec = float(raw.get("confirmed_audio_duration_sec") or 0.0)
            ambiguous_bytes = int(raw.get("ambiguous_audio_bytes") or 0)
            attempted_bytes = int(raw.get("attempted_audio_bytes") or (confirmed_bytes + ambiguous_bytes))
            checkpoint_payload: Dict[str, Any] = {
                "provider": provider_val,
                "tenant_id": self.tenant_id,
                "agent_id": self.agent_id,
                "session_id": self.session_id,
                "checkpoint_sequence": seq,
                "cumulative_confirmed_audio_bytes": confirmed_bytes,
                "cumulative_confirmed_audio_duration_sec": confirmed_sec,
                "attempted_audio_bytes": attempted_bytes,
                "ambiguous_audio_bytes": ambiguous_bytes,
                "session_elapsed_sec": float(raw.get("session_elapsed_sec") or 0.0),
                "max_audio_duration_sec": float(raw["max_audio_duration_sec"]) if raw.get("max_audio_duration_sec") is not None else None,
                "max_session_duration_sec": float(raw["max_session_duration_sec"]) if raw.get("max_session_duration_sec") is not None else None,
                "limit_reached": bool(raw.get("limit_reached", False)),
                "transmission_accounting_status": str(raw.get("transmission_accounting_status") or "IDLE"),
                "checkpoint_timestamp": time.time(),
            }
            timeout_sec = max(0.5, min(2.0, self._stt_checkpoint_interval_sec))
            await asyncio.wait_for(
                asyncio.to_thread(
                    self.model_repo.append_voice_event,
                    tenant_id=self.tenant_id,
                    agent_id=self.agent_id,
                    session_id=self.session_id,
                    idempotency_key=f"stt:checkpoint:{self.session_id}:{seq}",
                    event_type="stt.usage_checkpoint",
                    payload=checkpoint_payload,
                ),
                timeout=timeout_sec,
            )
            self._last_stt_checkpoint_at = time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err_tag = f"stt.checkpoint:{type(exc).__name__}"
            logger.error(
                "Failed to persist STT usage checkpoint for tenant '%s' session '%s': %s",
                self.tenant_id,
                self.session_id,
                type(exc).__name__,
            )
            self._stt_checkpoint_failed = True
            if err_tag not in self.cleanup_errors:
                self.cleanup_errors.append(err_tag)
            if self.on_event:
                self.on_event(
                    VoiceEvent(
                        event_type=VoiceEventType.ERROR,
                        session_id=self.session_id,
                        tenant_id=self.tenant_id,
                        payload={"error_code": "STT_USAGE_CHECKPOINT_FAILED", "message": err_tag},
                    )
                )
            if type(self.stt).__name__ == "DeepgramSTT":
                await self.terminate(reason="STT_ACCOUNTING_UNAVAILABLE")
                raise RuntimeError(f"Durable Deepgram STT checkpointing unavailable ({type(exc).__name__})") from exc
        finally:
            self._stt_checkpoint_in_flight = False

    def _persist_stt_usage_summary(self) -> None:
        """Persists captured STT usage summary via idempotent append_voice_event; surfaces errors explicitly."""
        if self._stt_usage_persisted or self._pending_stt_usage_summary is None:
            return
        if self.model_repo is None or not hasattr(self.model_repo, "append_voice_event"):
            return
        try:
            self.model_repo.append_voice_event(
                tenant_id=self.tenant_id,
                agent_id=self.agent_id,
                session_id=self.session_id,
                idempotency_key="stt:usage_summary",
                event_type="stt.usage_summary",
                payload=self._pending_stt_usage_summary,
            )
            self._stt_usage_persisted = True
            self._stt_usage_persist_error = None
        except Exception as exc:
            err_tag = f"stt.usage_persist:{type(exc).__name__}"
            logger.error(
                "Failed to persist STT usage summary for tenant '%s' session '%s': %s",
                self.tenant_id,
                self.session_id,
                type(exc).__name__,
            )
            self._stt_usage_persist_error = err_tag
            if err_tag not in self.cleanup_errors:
                self.cleanup_errors.append(err_tag)
            if self.on_event:
                self.on_event(
                    VoiceEvent(
                        event_type=VoiceEventType.ERROR,
                        session_id=self.session_id,
                        tenant_id=self.tenant_id,
                        payload={"error_code": "STT_USAGE_PERSIST_FAILED", "message": err_tag},
                    )
                )

    async def terminate(self, reason: str = "NORMAL_COMPLETION", *, cleanup_timeout_sec: float = 2.0) -> None:
        if self._terminated:
            if not self._stt_usage_persisted and self._pending_stt_usage_summary is not None:
                self._persist_stt_usage_summary()
            return
        self._terminated = True
        self._is_active = False
        self.state = ConversationState.TERMINATED
        self.end_time = time.time()
        self._capture_buffer.clear()

        if self._stt_task and not self._stt_task.done():
            self._stt_task.cancel()
            try:
                await asyncio.wait_for(self._stt_task, timeout=cleanup_timeout_sec)
            except (asyncio.CancelledError, TimeoutError, Exception):
                pass
            self._stt_task = None

        # Capture STT usage snapshot BEFORE closing/discarding the STT adapter.
        self._capture_stt_usage_summary(termination_reason=reason)

        current_task_for_lease = asyncio.current_task()
        if self._lease_renewal_task and self._lease_renewal_task is not current_task_for_lease:
            if not self._lease_renewal_task.done():
                self._lease_renewal_task.cancel()
                try:
                    await asyncio.wait_for(self._lease_renewal_task, timeout=cleanup_timeout_sec)
                except (asyncio.CancelledError, TimeoutError, Exception):
                    pass
            self._lease_renewal_task = None

        try:
            if self._stt_initialized:
                self._stt_initialized = False
                try:
                    await asyncio.wait_for(self.stt.close(), timeout=cleanup_timeout_sec)
                except Exception as exc:
                    self.cleanup_errors.append(f"stt.close:{type(exc).__name__}")

            if self._tts_initialized:
                self._tts_initialized = False
                try:
                    await asyncio.wait_for(self.tts.close(), timeout=cleanup_timeout_sec)
                except Exception as exc:
                    self.cleanup_errors.append(f"tts.close:{type(exc).__name__}")

            if self.n8n_bridge is not None and hasattr(self.n8n_bridge, "cancel_pending"):
                try:
                    await asyncio.wait_for(self.n8n_bridge.cancel_pending(), timeout=cleanup_timeout_sec)
                except Exception as exc:
                    self.cleanup_errors.append(f"n8n.cancel:{type(exc).__name__}")

            current_task = asyncio.current_task()
            pending_turns = [t for t in list(self._in_flight_turn_tasks) if not t.done() and t is not current_task]
            for t in pending_turns:
                t.cancel()
            if pending_turns:
                try:
                    await asyncio.wait_for(asyncio.gather(*pending_turns, return_exceptions=True), timeout=cleanup_timeout_sec)
                except Exception as exc:
                    self.cleanup_errors.append(f"turn_tasks.cancel:{type(exc).__name__}")
            self._in_flight_turn_tasks.difference_update(pending_turns)

            if self.session_registry is not None:
                self.session_registry.mark_terminated(self.session_id)

            if self._ownership_reserved and self.session_ownership_store is not None:
                try:
                    if self.claim_assigned_session and hasattr(self.session_ownership_store, "release_worker_session"):
                        self.session_ownership_store.release_worker_session(
                            session_id=self.session_id,
                            tenant_id=self.tenant_id,
                            agent_id=self.agent_id,
                            worker_id=self.worker_id,
                            reason=reason,
                            mark_failed=(reason == "STARTUP_FAILED"),
                        )
                    else:
                        self.session_ownership_store.terminate_agent_session(
                            session_id=self.session_id,
                            tenant_id=self.tenant_id,
                            agent_id=self.agent_id,
                            worker_id=self.worker_id,
                            reason=reason,
                            mark_failed=(reason == "STARTUP_FAILED"),
                        )
                except Exception as exc:
                    self.cleanup_errors.append(f"session_ownership.terminate:{type(exc).__name__}")
        finally:
            self._persist_stt_usage_summary()

        self.emit_event(
            VoiceEventType.SESSION_ENDED,
            {
                "reason": reason,
                "duration_seconds": round(self.end_time - self.start_time, 2),
                "turns_count": len(self.history),
            },
        )
