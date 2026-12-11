# Nexus Agent Platform — Phase 3C.1: Real-Time Voice Engine Architecture

**Date:** `2026-11-27`  
**Phase:** `3C.1 — Real-Time Voice Engine Foundation`  
**Operating Strategy:** Internal/private R&D first, hybrid architecture preserving all Nexus Phase 3B.2.x media, security, and telephony boundaries; commercial deployment remains unauthorized in this phase.

---

## 1. Preserved Existing Nexus Architecture (§2)

Phase 3C.1 layers strictly above and beside existing Nexus infrastructure without modifying Phase 3B components:

| Nexus Component | Existing File / Reference | Preserved Responsibility |
| :--- | :--- | :--- |
| **LiveKit SFU Runtime** | [`livekit_agent.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/livekit_agent.py) | Real-time WebRTC rooms, track publication, generation-isolated rooms, Silero VAD. |
| **Media Egress Fence** | [`egress_gate.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/egress_gate.py) | Cancellation-aware publication & carrier egress fencing (`OPEN -> CLOSING -> CLOSED`). |
| **CarrierMediaEdge & Telephony Adapters** | `poc/voice-agent/src/telephony/` | External carrier WebSocket security boundary, Twilio & Exotel adapters, inbound capability minting. |
| **PostgreSQL Session & Fencing Persistence** | `poc/voice-agent/src/core/` | Durable session ownership, takeover fencing generations, RLS tenant isolation, idempotency. |
| **Model Manager** | [`model_manager.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_manager.py) | Provider selection, routing, credential mode (`CENTRAL` / `TENANT`), usage accounting. |
| **Observability & Security** | [`observability.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/observability.py), [`security.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/security.py) | Prometheus registry, trace redaction (`scrub_sensitive_string`), PII redaction (`VoiceSecurityValidator.redact_pii`). |
| **Existing Speech Adapters** | [`base.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/speech/base.py), [`factory.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/speech/factory.py) | `DeepgramSTT`, `CartesiaTTS`, `ElevenLabsTTS`, strict-mode mock prohibitions. |
| **MCP & n8n** | Platform control plane | Tool integration (`MCP`) and asynchronous workflow orchestration (`n8n`). |

---

## 2. Hybrid Real-Time Engine Logical Components (§3)

```
┌─────────────────────────────────────────────────────────────────────────┐
│             LiveKit SFU  /  CarrierMediaEdge (Twilio & Exotel)          │
└───────────────────────────────┬──────────────────────────┬──────────────┘
                                │ AudioInputFrame          ▲ AudioOutputFrame
                                ▼ (PCM16 reference)        │ (bounded queue)
┌─────────────────────────────────────────────────────────────────────────┐
│                    A. Nexus Voice Runtime & D. Session Manager          │
│  [session_manager.py: NexusVoiceRuntime, VoiceSessionManager]           │
│  • External ownership/fencing validator hook (PostgreSQL authoritative) │
│  • Lifecycle FSM: INITIALIZING -> ACTIVE -> INTERRUPTED -> DRAINING     │
│  • Bounded input/output queues, per-tenant & global concurrency caps    │
│  • Parent -> turn CancellationContext (barge-in + timeout propagation)  │
└──────────────┬──────────────────────────┬───────────────────────────────┘
               │ StreamingSTTEngine       │ StreamingTTSEngine
               ▼ (SpeechEngineRegistry)   ▼ (Zero Silent Fallback)
┌──────────────────────────────┐  ┌───────────────────────────────────────┐
│  B. Real-Time Speech Engines │  │  C. VoiceStudio Compatibility Adapter │
│  • Deepgram / Cartesia / 11L │  │  [voicestudio_adapter.py]             │
│  • Future local M5 / GPU     │  │  • DISABLED BY DEFAULT (`enabled=False`)
│    engines (once qualified)  │  │  • Non-loopback private proxy + Bearer│
│  • Explicit mock ONLY in R&D │  │  • Offline/studio ONLY until gated    │
│    test harnesses            │  │  • Clone/design restricted to admin   │
└──────────────────────────────┘  └───────────────────────────────────────┘
               │                          │
               ▼                          ▼
┌─────────────────────────────────────────────────────────────────────────┐
│                    E. Observability & Consent Governance                │
│  [observability.py: VoiceObservabilityCollector, VoiceConsentRegistry]  │
│  • p50 / p95 / p99 TTFA, STT, LLM TTFT, TTS, E2E turn, RTF, cancel ms  │
│  • Reuses VoiceSecurityValidator.redact_pii + scrub_sensitive_string   │
│  • Never logs raw audio bytes, Bearer tokens, DSNs, or unredacted PII   │
└─────────────────────────────────────────────────────────────────────────┘
```

### Component Breakdown

1. **A. Nexus Voice Runtime (`NexusVoiceRuntime` in [`session_manager.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/session_manager.py)):**
   - Owns turn execution inside an active `ManagedSessionState`.
   - Coordinates streaming `AudioInputFrame` ingestion -> `StreamingSTTEngine` endpointing (`is_final` + `end_of_turn`) -> PII-redacted transcript handoff to async LLM callback -> `StreamingTTSEngine` synthesis -> bounded `AudioOutputFrame` emission.
   - Implements cooperative barge-in (`trigger_barge_in`) by cancelling the turn `CancellationContext`, draining stale outbound frames immediately, and recording `cancellation_latency_ms`.
   - Enforces explicit `stt_timeout_ms` and `tts_timeout_ms` deadlines.

2. **B. Speech Engine Interface (`StreamingSTTEngine`, `StreamingTTSEngine`, `SpeechEngineRegistry` in [`interfaces.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/interfaces.py)):**
   - Provider-independent async interfaces parameterized by `VoiceSessionContext`, `SpeechGenerationRequest`, and `CancellationContext`.
   - Explicit `SpeechEngineCapabilities` and `SpeechEngineHealth` expose whether true token streaming and mid-stream cancellation are supported.
   - `SpeechEngineRegistry` enforces strict license gating and fails closed on missing engines or unapproved mocks (`SpeechMockProhibitedError`, `SpeechProviderFailureError`, `SpeechLicenseBlockedError`).

3. **C. VoiceStudio Compatibility Adapter (`VoiceStudioCompatibilityAdapter` in [`voicestudio_adapter.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/voicestudio_adapter.py)):**
   - Isolated behind authenticated private boundary (`VoiceStudioAdapterConfig`), **disabled by default**.
   - Retains upstream VoiceStudio untouched (no fork) for optional offline/studio workloads, strictly isolated from real-time call paths until performance, cancellation, security, and licensing gates pass.

4. **D. Session Manager (`VoiceSessionManager`, `VoiceConsentRegistry` in [`session_manager.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/session_manager.py)):**
   - Rejects `ownership_authority="process_local_only"` on construction; invokes injected `ownership_validator(session_id, fencing_generation)` on session creation, retrieval, and streaming chunk publication so distributed PostgreSQL lease state remains authoritative.
   - Keys sessions and consent records strictly by `(tenant_id, session_id)` / `(tenant_id, consent_record_id)` to prevent cross-tenant collisions or leakage.

5. **E. Observability (`VoiceObservabilityCollector` in [`observability.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/observability.py)):**
   - Captures `ttfa_ms`, `stt_latency_ms`, `llm_ttft_ms`, `tts_latency_ms`, `end_to_end_turn_ms`, `rtf`, `cancellation_latency_ms`, `queue_depth`, `memory_mb`, and `gpu_memory_mb`.
   - Reuses `VoiceSecurityValidator.redact_pii`, `scrub_sensitive_string`, `sanitize_telemetry_value`, `sanitize_tenant_id`, and `hash_pii`.
