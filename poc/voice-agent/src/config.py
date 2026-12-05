"""Configuration loader and strongly-typed dataclasses for the Nexus Voice Agent PoC."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional


@dataclass
class AgentConfig:
    agent_id: str = "nexus-voice-poc-01"
    tenant_id: str = "tenant-sandbox-001"
    name: str = "Nexus Support Assistant"
    system_prompt: str = "You are a helpful, concise AI voice assistant for Nexus Agent Platform."
    disclosure_message: str = (
        "Hello, I am the Nexus AI voice assistant. This call is conducted by artificial "
        "intelligence and may be recorded for training and quality purposes."
    )


@dataclass
class DeepgramConfig:
    model: str = "nova-3"
    conversational_model: str = "flux-general-multi"
    language: str = "en"
    punctuate: bool = True
    endpointing_ms: int = 300
    api_key_env: str = "DEEPGRAM_API_KEY"


@dataclass
class CartesiaConfig:
    model_id: str = "sonic-3.6"
    voice_id: str = "a0e99841-438c-4a64-b679-ae501e7d6091"
    sample_rate: int = 24000
    encoding: str = "pcm_s16le"
    api_key_env: str = "CARTESIA_API_KEY"


@dataclass
class ElevenLabsConfig:
    model_id: str = "eleven_flash_v2_5"
    voice_id: str = "21m00Tcm4TlvDq8ikWAM"
    api_key_env: str = "ELEVENLABS_API_KEY"


@dataclass
class SpeechConfig:
    stt_provider: str = "mock"  # "mock", "deepgram_nova3", "deepgram_flux"
    tts_provider: str = "mock"  # "mock", "cartesia_sonic", "elevenlabs_flash"
    deepgram: DeepgramConfig = field(default_factory=DeepgramConfig)
    cartesia: CartesiaConfig = field(default_factory=CartesiaConfig)
    elevenlabs: ElevenLabsConfig = field(default_factory=ElevenLabsConfig)


@dataclass
class TwilioConfig:
    account_sid_env: str = "TWILIO_ACCOUNT_SID"
    auth_token_env: str = "TWILIO_AUTH_TOKEN"
    webhook_url: str = "https://voice.nexus-agent.internal/api/v1/telephony/twilio/incoming"
    stream_url: str = "wss://voice.nexus-agent.internal/ws/twilio/media"


@dataclass
class ExotelConfig:
    api_key_env: str = "EXOTEL_API_KEY"
    api_token_env: str = "EXOTEL_API_TOKEN"
    subdomain_env: str = "EXOTEL_SUBDOMAIN"
    callback_url: str = "https://voice.nexus-agent.internal/api/v1/telephony/exotel/callback"


@dataclass
class CircuitBreakerConfig:
    failure_threshold: int = 3
    recovery_timeout_seconds: int = 60


@dataclass
class TelephonyConfig:
    default_carrier: str = "twilio"  # "twilio" or "exotel"
    circuit_breaker: CircuitBreakerConfig = field(default_factory=CircuitBreakerConfig)
    twilio: TwilioConfig = field(default_factory=TwilioConfig)
    exotel: ExotelConfig = field(default_factory=ExotelConfig)


@dataclass
class ToolsConfig:
    enabled_tools: List[str] = field(default_factory=lambda: ["get_store_hours", "check_appointment", "request_reschedule"])
    acoustic_filler_threshold_ms: int = 400
    acoustic_filler_phrase: str = "Looking that up for you right now..."


@dataclass
class N8NConfig:
    webhook_url: str = "http://localhost:5678/webhook/test-voice-action"
    timeout_seconds: float = 2.0
    max_retries: int = 2


@dataclass
class CallingHoursConfig:
    start_hour: int = 9
    end_hour: int = 21


@dataclass
class SecurityConfig:
    ai_identity_disclosure_mandatory: bool = True
    enforce_recording_consent: bool = True
    pii_redaction_enabled: bool = True
    max_call_duration_seconds: int = 900
    max_concurrent_calls: int = 5
    allowed_calling_hours: CallingHoursConfig = field(default_factory=CallingHoursConfig)
    blocked_destination_patterns: List[str] = field(
        default_factory=lambda: [r"^\+?1?900", r"^\+?1?976", r"^\+?1?809\d{7}", r"^\+?881", r"^\+?882"]
    )


@dataclass
class VoicePlatformConfig:
    environment: str = "development_isolated"
    agent: AgentConfig = field(default_factory=AgentConfig)
    speech: SpeechConfig = field(default_factory=SpeechConfig)
    telephony: TelephonyConfig = field(default_factory=TelephonyConfig)
    tools: ToolsConfig = field(default_factory=ToolsConfig)
    n8n: N8NConfig = field(default_factory=N8NConfig)
    security: SecurityConfig = field(default_factory=SecurityConfig)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> VoicePlatformConfig:
        agent_data = data.get("agent", {})
        speech_data = data.get("speech", {})
        telephony_data = data.get("telephony", {})
        tools_data = data.get("tools", {})
        n8n_data = data.get("n8n", {})
        sec_data = data.get("security", {})

        return cls(
            environment=data.get("environment", "development_isolated"),
            agent=AgentConfig(
                agent_id=agent_data.get("agent_id", "nexus-voice-poc-01"),
                tenant_id=agent_data.get("tenant_id", "tenant-sandbox-001"),
                name=agent_data.get("name", "Nexus Support Assistant"),
                system_prompt=agent_data.get("system_prompt", ""),
                disclosure_message=agent_data.get("disclosure_message", ""),
            ),
            speech=SpeechConfig(
                stt_provider=speech_data.get("stt_provider", "mock"),
                tts_provider=speech_data.get("tts_provider", "mock"),
                deepgram=DeepgramConfig(**speech_data.get("deepgram", {})),
                cartesia=CartesiaConfig(**speech_data.get("cartesia", {})),
                elevenlabs=ElevenLabsConfig(**speech_data.get("elevenlabs", {})),
            ),
            telephony=TelephonyConfig(
                default_carrier=telephony_data.get("default_carrier", "twilio"),
                circuit_breaker=CircuitBreakerConfig(**telephony_data.get("circuit_breaker", {})),
                twilio=TwilioConfig(**telephony_data.get("twilio", {})),
                exotel=ExotelConfig(**telephony_data.get("exotel", {})),
            ),
            tools=ToolsConfig(
                enabled_tools=tools_data.get("enabled_tools", []),
                acoustic_filler_threshold_ms=tools_data.get("acoustic_filler_threshold_ms", 400),
                acoustic_filler_phrase=tools_data.get("acoustic_filler_phrase", "Looking that up for you right now..."),
            ),
            n8n=N8NConfig(
                webhook_url=n8n_data.get("webhook_url", "http://localhost:5678/webhook/test-voice-action"),
                timeout_seconds=n8n_data.get("timeout_seconds", 2.0),
                max_retries=n8n_data.get("max_retries", 2),
            ),
            security=SecurityConfig(
                ai_identity_disclosure_mandatory=sec_data.get("ai_identity_disclosure_mandatory", True),
                enforce_recording_consent=sec_data.get("enforce_recording_consent", True),
                pii_redaction_enabled=sec_data.get("pii_redaction_enabled", True),
                max_call_duration_seconds=sec_data.get("max_call_duration_seconds", 900),
                max_concurrent_calls=sec_data.get("max_concurrent_calls", 5),
                allowed_calling_hours=CallingHoursConfig(**sec_data.get("allowed_calling_hours", {})),
                blocked_destination_patterns=sec_data.get("blocked_destination_patterns", []),
            ),
        )

    @classmethod
    def load_from_file(cls, path: str | Path) -> VoicePlatformConfig:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return cls.from_dict(data)
