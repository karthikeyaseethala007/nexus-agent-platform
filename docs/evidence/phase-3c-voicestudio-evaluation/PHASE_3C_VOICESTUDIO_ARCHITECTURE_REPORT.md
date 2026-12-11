# Nexus Agent Platform — Phase 3C: VoiceStudio Architecture & Integration Report

**Evaluation Date:** `2026-11-27`  
**Upstream Reference:** `https://github.com/debpalash/VoiceStudio`  
**Reviewed Release / Commit:** Tag `v0.5.9-beta.9` / Commit `a9c0b550ea1322f97cfc052632c8f0450b153794` (`pushed_at: 2026-11-27T12:43:08Z`)  
**Status:** Isolated architecture evaluation only (zero runtime changes, zero installations, zero weight downloads).

---

## 1. Preserved Nexus Architecture Decision (§1)

Phase 3C preserves all established Nexus control-plane, security, and telephony boundaries:
- **LiveKit SFU** remains the sole real-time WebRTC room and media transport.
- **CarrierMediaEdge** remains the carrier-facing security and media boundary (Twilio & Exotel remain independent adapters).
- **Nexus Model Manager** (`poc/voice-agent/src/core/model_manager.py`) remains responsible for tenant authorization, provider selection, routing, fallback safety, credentials, and usage accounting.
- **MCP** remains the common tool integration layer, and **n8n** remains the business workflow orchestrator.

**Architectural Verdict:** VoiceStudio (`debpalash/VoiceStudio`) is designed as an **Electron desktop app + managed local FastAPI/Python backend (`localhost:3900`)** targeting single-user/team studio workflows (voice design, voice cloning, dubbing, audiobook narration, dictation, transcription). It is evaluated strictly as an **optional, sandboxed local/private speech service behind a Nexus-controlled adapter** — NOT a replacement for LiveKit, CarrierMediaEdge, Twilio/Exotel adapters, or Nexus real-time voice infrastructure.

---

## 2. Proposed Integration Topology (§8)

```
Nexus Agent / Workflow (n8n / Control Plane)
   │
   ▼  (Tenant-scoped authz + Consent check + Operation RBAC + Budgets)
Nexus Model Manager / Speech Policy Layer
   │
   ├── Real-time PSTN / WebRTC Call Path (PRESERVED):
   │      DeepgramSTT / CartesiaTTS / ElevenLabsTTS via LiveKit
   │      (VoiceStudio NOT enabled for real-time calls unless qualified later; NO auto-fallback)
   │
   └── Offline / Studio / Background Path (PROPOSED OPTIONAL):
          VoiceStudioAdapter  ──(Authenticated Private Loopback/IPC + Size/Timeout Fence)──► Local VoiceStudio Backend
             • TTS_GENERATION      -> POST /generate or POST /v1/audio/speech (async/batch)
             • VOICE_DESIGN        -> POST /design/describe + admin-gated profile save
             • VOICE_CLONING       -> Admin-only POST /profiles + consent provenance gate
             • TRANSCRIPTION       -> POST /v1/audio/transcriptions or POST /transcribe
             • AUDIO_PRODUCTION    -> Offline narration / dubbing / batch jobs
```

---

## 3. Workload Separation & Anti-Fallback Rules (§8)

1. **Real-Time Call Path:** Keep `DeepgramSTT`, `CartesiaTTS`, and `ElevenLabsTTS` ([factory.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/speech/factory.py)) as primary production/staging call engines.
   - Upstream VoiceStudio inspection (`tts_stream.py`, `openai_compat.py`, `tts_backend.py`) confirms only `MLXAudioBackend` implements token/frame-level `stream_audio`, gated by a global single-slot mutex (`_native_pcm_lock`, 429 busy on concurrent requests). All other backends including default `OmniVoiceBackend` synthesize **complete sentences synchronously** before slicing into 200ms (`4800` samples @ 24kHz) WebSocket frames, plus engine switching calls `evict_other_tts_engines()`.
   - Therefore, automatic fallback from cloud TTS to VoiceStudio during live calls **must remain disabled** unless a specific engine + device clears strict latency/concurrency qualification.
2. **Offline / Background Production Path:** Suitable candidate (pending licensing & sandbox resolution) for async narration, batch audio generation, video dubbing, non-real-time transcription, and administrator-approved voice-profile preparation.

---

## 4. Proposed Nexus Adapter Interface Contract (§8 & §10 — Design Specification Only)

> **Important:** Design specification only — NOT integrated into `poc/voice-agent/src/`.

```python
from __future__ import annotations

import abc
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, AsyncIterator, Dict, Optional


class VoiceStudioOperation(str, Enum):
    TTS_GENERATION = "TTS_GENERATION"
    VOICE_DESIGN = "VOICE_DESIGN"
    VOICE_CLONING = "VOICE_CLONING"
    TRANSCRIPTION = "TRANSCRIPTION"
    AUDIO_PRODUCTION = "AUDIO_PRODUCTION"


class VoiceStudioErrorCategory(str, Enum):
    UNAUTHORIZED_OR_CONSENT_DENIED = "UNAUTHORIZED_OR_CONSENT_DENIED"
    LICENSE_NOT_CLEARED = "LICENSE_NOT_CLEARED"
    BACKEND_UNAVAILABLE = "BACKEND_UNAVAILABLE"      # fails closed
    ENGINE_BUSY_RETRYABLE = "ENGINE_BUSY_RETRYABLE"  # upstream 429 / 503 Retry-After
    INPUT_INVALID = "INPUT_INVALID"                  # size/format/duration violation
    TIMEOUT = "TIMEOUT"
    INTERNAL_ERROR = "INTERNAL_ERROR"


@dataclass(frozen=True)
class VoiceStudioAuthContext:
    tenant_id: str
    agent_id: str
    principal_id: str
    correlation_id: str
    permitted_operations: frozenset[VoiceStudioOperation]
    consent_record_id: Optional[str] = None          # required for VOICE_CLONING / cloned voice use


@dataclass(frozen=True)
class VoiceStudioTTSRequest:
    text: str
    language: str
    voice_profile_id: str                            # tenant-scoped logical ID mapped to backend profile ID
    engine_id: str                                   # explicit engine; no silent fallback
    output_format: str = "pcm_s16le"                 # "pcm_s16le" | "wav" | "mp3" | "opus"
    sample_rate: int = 24000
    streaming: bool = False
    timeout_sec: float = 30.0
    max_text_chars: int = 4096


@dataclass(frozen=True)
class VoiceStudioUsageMetrics:
    correlation_id: str
    tenant_id: str
    agent_id: str
    operation: VoiceStudioOperation
    engine_id: str
    model_id: str
    audio_duration_sec: float
    ttfa_ms: Optional[float]
    generation_time_sec: float
    rtf: Optional[float]
    peak_memory_mb: Optional[float] = None


@dataclass(frozen=True)
class VoiceStudioAudioChunk:
    audio_bytes: bytes
    sample_rate: int
    format: str
    sequence: int
    is_final: bool
    usage: Optional[VoiceStudioUsageMetrics] = None


@dataclass(frozen=True)
class VoiceStudioTranscriptionRequest:
    audio_bytes: bytes
    mime_type: str
    language: Optional[str] = None
    max_bytes: int = 25 * 1024 * 1024
    max_duration_sec: float = 600.0
    timeout_sec: float = 120.0


class BaseVoiceStudioAdapter(abc.ABC):
    """Nexus-controlled security & normalization boundary around local VoiceStudio."""

    @abc.abstractmethod
    async def synthesize_tts(
        self,
        auth: VoiceStudioAuthContext,
        req: VoiceStudioTTSRequest,
    ) -> AsyncIterator[VoiceStudioAudioChunk]:
        """Normalizes TTS synthesis, checks license/consent/tenant ACL, and enforces timeout/cancellation."""

    @abc.abstractmethod
    async def cancel_generation(self, auth: VoiceStudioAuthContext, correlation_id: str) -> bool:
        """Closes underlying WS/HTTP stream cleanly and records cancellation latency."""

    @abc.abstractmethod
    async def design_voice(
        self,
        auth: VoiceStudioAuthContext,
        *,
        name: str,
        description: str,
        language: str,
        save_profile: bool = False,
    ) -> Dict[str, Any]:
        """Requires VOICE_DESIGN permission; saving persists tenant ownership + audit record."""

    @abc.abstractmethod
    async def clone_voice(
        self,
        auth: VoiceStudioAuthContext,
        *,
        name: str,
        reference_audio: bytes,
        reference_transcript: Optional[str],
        consent_attestation_token: str,
    ) -> Dict[str, Any]:
        """Admin-gated VOICE_CLONING only; fails closed without verified speaker consent provenance."""

    @abc.abstractmethod
    async def transcribe(
        self,
        auth: VoiceStudioAuthContext,
        req: VoiceStudioTranscriptionRequest,
    ) -> Dict[str, Any]:
        """Size/format/duration validated local transcription returning text + timestamps."""
```

Note how `BaseVoiceStudioAdapter.synthesize_tts` maps cleanly onto Nexus's `BaseTTS.synthesize_stream` (`TTSAudioChunk(audio_bytes, sample_rate, is_final, format)` in [base.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/speech/base.py#L20-L72)) via a future real-time wrapper **only** if a target engine passes latency and concurrency benchmarks.
