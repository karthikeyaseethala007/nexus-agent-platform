"""
Shared Speech Engine Factory (STT/TTS) for Worker & Control-Plane Media Runtime.
Phase 3B.2.2 P0.1 (C1): Prevents mock speech substitution in staging/production.
"""

from __future__ import annotations

import os
from typing import Any, Callable, Optional, Tuple

from livekit.plugins import cartesia as lk_cartesia
from livekit.plugins import deepgram as lk_deepgram
from livekit.plugins import elevenlabs as lk_elevenlabs

from src.core.config_schema import CanonicalRuntimeConfig, ConfigurationError
from src.speech.base import BaseSTT, BaseTTS
from src.speech.cartesia_tts import CartesiaTTS
from src.speech.deepgram_stt import DeepgramSTT
from src.speech.elevenlabs_tts import ElevenLabsTTS
from src.speech.mock_speech import MockSTT, MockTTS
from src.core.qualification_guardrails import (
    CartesiaCreditBudgetConfig,
    CartesiaSessionCreditTracker,
)
from src.core.transport import TransportMode


def assert_guarded_speech_engines(
    *,
    stt: Optional[Any],
    tts: Optional[Any],
    strict: bool = False,
    production: bool = False,
) -> None:
    """Rejects unguarded LiveKit STT/TTS plugins and enforces guarded adapter limits in strict/production mode."""
    if stt is not None and isinstance(stt, lk_deepgram.STT):
        raise ConfigurationError("Unguarded LiveKit Deepgram plugin adapter is prohibited; use guarded DeepgramSTT.")
    if tts is not None and isinstance(tts, (lk_cartesia.TTS, lk_elevenlabs.TTS)):
        raise ConfigurationError("Unguarded LiveKit TTS plugin adapter is prohibited; use guarded CartesiaTTS.")

    if not strict:
        return

    if isinstance(stt, MockSTT) or isinstance(tts, MockTTS):
        raise ConfigurationError("MockSTT/MockTTS are prohibited in strict mode.")
    if not isinstance(stt, DeepgramSTT):
        raise ConfigurationError(f"Strict mode requires guarded DeepgramSTT, got {type(stt).__name__}.")
    if stt.max_audio_duration_sec is None or stt.max_audio_duration_sec <= 0:
        raise ConfigurationError("Strict mode DeepgramSTT requires positive max_audio_duration_sec.")
    if stt.max_session_duration_sec is None or stt.max_session_duration_sec <= 0:
        raise ConfigurationError("Strict mode DeepgramSTT requires positive max_session_duration_sec.")
    if not isinstance(tts, CartesiaTTS):
        raise ConfigurationError(f"Strict mode requires guarded CartesiaTTS, got {type(tts).__name__}.")
    if tts.credit_tracker is None:
        raise ConfigurationError("Strict mode CartesiaTTS requires an active CartesiaSessionCreditTracker.")


def build_speech_engines(
    cfg: CanonicalRuntimeConfig,
    *,
    stt: Optional[BaseSTT] = None,
    tts: Optional[BaseTTS] = None,
    tenant_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> Tuple[BaseSTT, BaseTTS]:
    """Constructs or validates STT/TTS engines; strictly prohibits mocks in staging/production."""
    if cfg.strict_mode and (isinstance(stt, MockSTT) or isinstance(tts, MockTTS)):
        raise ConfigurationError(
            f"Mock STT/TTS engines are prohibited in strict environment '{cfg.env}'."
        )

    if stt is not None:
        resolved_stt = stt
    elif cfg.stt_provider == "deepgram":
        if not (os.environ.get("DEEPGRAM_API_KEY") or "").strip():
            raise ConfigurationError("DEEPGRAM_API_KEY is required when NEXUS_STT_PROVIDER=deepgram.")
        resolved_stt = DeepgramSTT(
            model=os.environ.get("DEEPGRAM_MODEL", "nova-3"),
            max_audio_duration_sec=cfg.deepgram_max_audio_duration_sec,
            max_session_duration_sec=cfg.deepgram_max_session_duration_sec,
        )
    elif cfg.stt_provider == "mock" and not cfg.strict_mode:
        resolved_stt = MockSTT()
    else:
        raise ConfigurationError(f"Unsupported or prohibited STT provider '{cfg.stt_provider}' for env '{cfg.env}'.")

    if tts is not None:
        resolved_tts = tts
    elif cfg.tts_provider == "cartesia":
        if not (os.environ.get("CARTESIA_API_KEY") or "").strip():
            raise ConfigurationError("CARTESIA_API_KEY is required when NEXUS_TTS_PROVIDER=cartesia.")
        credit_tracker = None
        if tenant_id and session_id:
            credit_tracker = CartesiaSessionCreditTracker(
                tenant_id=tenant_id,
                session_id=session_id,
                config=CartesiaCreditBudgetConfig(
                    max_chars_per_turn=cfg.cartesia_max_chars_per_turn,
                    max_chars_per_session=cfg.cartesia_max_chars_per_session,
                    max_turns_per_session=cfg.cartesia_max_turns_per_session,
                    verified_remaining_credits=cfg.cartesia_verified_remaining_credits,
                    require_verified_balance_for_live=cfg.strict_mode,
                ),
            )
        resolved_tts = CartesiaTTS(
            model_id=os.environ.get("CARTESIA_MODEL", "sonic-3"),
            credit_tracker=credit_tracker,
            transport_mode=TransportMode.LIVE if cfg.strict_mode else TransportMode.INJECTED,
        )
    elif cfg.tts_provider == "elevenlabs":
        if not (os.environ.get("ELEVENLABS_API_KEY") or "").strip():
            raise ConfigurationError("ELEVENLABS_API_KEY is required when NEXUS_TTS_PROVIDER=elevenlabs.")
        resolved_tts = ElevenLabsTTS()
    elif cfg.tts_provider == "mock" and not cfg.strict_mode:
        resolved_tts = MockTTS()
    else:
        raise ConfigurationError(f"Unsupported or prohibited TTS provider '{cfg.tts_provider}' for env '{cfg.env}'.")

    if cfg.strict_mode:
        if isinstance(resolved_stt, lk_deepgram.STT) or isinstance(resolved_tts, (lk_cartesia.TTS, lk_elevenlabs.TTS)):
            raise ConfigurationError("Unguarded LiveKit STT/TTS plugin adapters are prohibited in strict mode.")
        if isinstance(resolved_stt, DeepgramSTT) and (
            not resolved_stt.max_audio_duration_sec or not resolved_stt.max_session_duration_sec
        ):
            raise ConfigurationError("Strict mode DeepgramSTT requires positive audio and session duration limits.")

    return resolved_stt, resolved_tts


def make_speech_factories(
    cfg: CanonicalRuntimeConfig,
) -> Tuple[Callable[[], BaseSTT], Callable[[], BaseTTS]]:
    """
    Validates configuration up-front (fail closed) and returns per-session factories
    constructing configured STT and TTS instances for carrier WebSocket & worker sessions.
    """
    # Validate eagerly at startup so missing API keys or mock configs abort boot immediately
    build_speech_engines(cfg)

    def _create_stt() -> BaseSTT:
        s, _ = build_speech_engines(cfg)
        return s

    def _create_tts() -> BaseTTS:
        _, t = build_speech_engines(cfg)
        return t

    return _create_stt, _create_tts
