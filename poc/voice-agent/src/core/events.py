"""Event types and event bus structures for the Nexus Voice Agent runtime."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Optional


class VoiceEventType(str, Enum):
    # Session lifecycle
    SESSION_STARTED = "session.started"
    SESSION_ENDED = "session.ended"
    
    # Audio & Speech streaming
    AUDIO_INPUT_CHUNK = "audio.input_chunk"
    AUDIO_OUTPUT_CHUNK = "audio.output_chunk"
    
    # Voice Activity Detection (VAD)
    USER_SPEECH_START = "vad.speech_start"
    USER_SPEECH_STOP = "vad.speech_stop"
    
    # Speech-to-Text (STT)
    TRANSCRIPT_PARTIAL = "stt.transcript_partial"
    TRANSCRIPT_FINAL = "stt.transcript_final"
    
    # LLM Reasoning
    LLM_TOKEN = "llm.token"
    LLM_COMPLETED = "llm.completed"
    
    # Interruption & Turn control
    BARGE_IN_TRIGGERED = "turn.barge_in_triggered"
    BUFFER_CLEARED = "turn.buffer_cleared"
    
    # Tool Execution
    TOOL_INVOKED = "tool.invoked"
    TOOL_COMPLETED = "tool.completed"
    TOOL_FAILED = "tool.failed"
    ACOUSTIC_FILLER_PLAYED = "tool.acoustic_filler_played"
    
    # Telephony Lifecycle
    TELEPHONY_CALL_OFFERED = "telephony.call_offered"
    TELEPHONY_CALL_ANSWERED = "telephony.call_answered"
    TELEPHONY_CALL_COMPLETED = "telephony.call_completed"
    TELEPHONY_CARRIER_FAILED = "telephony.carrier_failed"
    TELEPHONY_CARRIER_FALLBACK = "telephony.carrier_fallback"
    
    # Security & Compliance
    CONSENT_DISCLOSURE_PLAYED = "security.consent_disclosure_played"
    CONSENT_REVOKED = "security.consent_revoked"
    PII_REDACTED = "security.pii_redacted"
    TOOL_BLOCKED = "security.tool_blocked"
    
    # Errors
    ERROR = "system.error"


@dataclass
class VoiceEvent:
    event_type: VoiceEventType
    session_id: str
    tenant_id: str
    payload: Dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)
    event_id: Optional[str] = None
