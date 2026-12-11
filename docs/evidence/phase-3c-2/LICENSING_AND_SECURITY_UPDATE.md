# Nexus Agent Platform — Phase 3C.2: Licensing & Security Update

**Date:** `2026-11-27`  
**Parent Baseline:** [`LICENSING_EVIDENCE_REGISTER.md`](file:///Users/karthikeya.s/Documents/agent/docs/evidence/phase-3c-1-realtime-voice-engine/LICENSING_EVIDENCE_REGISTER.md), [`SECURITY_REVIEW.md`](file:///Users/karthikeya.s/Documents/agent/docs/evidence/phase-3c-1-realtime-voice-engine/SECURITY_REVIEW.md)

---

## 1. Evidence Classification Summary

- **Implemented:** SDK/adapter license status tracking (`SpeechEngineCapabilities.license_status`), PostgreSQL RLS consent durability (`PostgresVoiceConsentRepository`), fail-closed API credential resolution, bounded payloads, and negative security checks.
- **Unit-tested:** Missing credentials, prohibited mocks, silent fallback blocking, PII redaction, duplicate sequences, stale fencing, and VoiceStudio loopback/admin/consent boundaries.
- **Integration-tested:** Cross-tenant PostgreSQL RLS isolation (`nexus_app` `NOBYPASSRLS`) and durable fencing validation against PostgreSQL 16.16.
- **Not tested / Requires external approval:** Vendor DPA legal execution for Deepgram/Cartesia/ElevenLabs, AGPL-3.0 legal opinion for isolated VoiceStudio, and any commercial model weight procurement.

---

## 2. Phase 3C.2 Provider & SDK Licensing Register Update (§9)

| Component / Provider | Exact Pinned Version | API / Model Identifier | Declared Commercial & Data Policy Notes | Evidence Reference | Review Status |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Deepgram (`DeepgramStreamingSTT`)** | Direct `websockets==17.4` client (`deepgram-sdk`: not installed; `livekit-plugins-deepgram==1.8.13` in venv) | `wss://api.deepgram.com/v1/listen`, `nova-3` / `flux` | Commercial API Terms; enterprise DPA & zero-data-retention / `mip_opt_out` election required for customer PII/PHI workloads. Adapter existence does NOT grant DPA clearance. | [`requirements.lock`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/requirements.lock), [`deepgram_adapter.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/deepgram_adapter.py) | `CLEARED_FOR_COMMERCIAL_REVIEW` |
| **Cartesia (`CartesiaStreamingTTS`)** | Direct `websockets==17.4` (`cartesia`: not installed; `livekit-plugins-cartesia==1.8.13` in venv) | `wss://api.cartesia.ai/tts/websocket`, `sonic-3` | Commercial API Terms; voice-ID rights, retention/training opt-out, and DPA approval required prior to production telephony. | [`requirements.lock`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/requirements.lock), [`cartesia_adapter.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/cartesia_adapter.py) | `CLEARED_FOR_COMMERCIAL_REVIEW` |
| **ElevenLabs (`ElevenLabsStreamingTTS`)** | Direct `websockets==17.4` (`elevenlabs`: not installed; `livekit-plugins-elevenlabs==1.8.13` in venv) | `wss://api.elevenlabs.io/v1/text-to-speech/{id}/stream-input`, `eleven_turbo_v2_5`, `output_format=pcm_24000` | Commercial API Terms; Enterprise tier / DPA required for HIPAA/PII zero-retention (`enable_logging=false` / ZDR) & commercial telephony. | [`requirements.lock`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/requirements.lock), [`elevenlabs_adapter.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/elevenlabs_adapter.py) | `CLEARED_FOR_COMMERCIAL_REVIEW` |
| **VoiceStudio & Local Weights** | `v0.5.9-beta.9` / `a9c0b55...` (`k2-fsa/OmniVoice` `CC-BY-NC`, 75 catalog models, `PyAV 15.1.0` GPL codecs) | Disabled by default (`enabled=False`) | Unused in live path; `CC-BY-NC` weights and GPL codecs prohibited from commercial paths; zero files downloaded/modified. | [`voicestudio_adapter.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/voicestudio_adapter.py) | `RESTRICTED` |
| **Nexus Resampling / Codecs** | Internal Python (`codecs.py`) + `livekit==1.2.1` (`Apache-2.0`) | `MuLawCodec`, `BandLimitedAudioResampler` | Pure-Python PCM/mu-law + Apache-2.0 LiveKit FFI; avoids GPL `x264`/`x265` redistribution exposure. | [`codecs.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/telephony/codecs.py) | `CLEARED_FOR_INTERNAL_R_AND_D` |

---

## 3. Verified Negative Security Boundaries

- **Auth & Secret Hygiene:** Missing provider credentials raise `SpeechUnauthorizedError`; URLs contain zero API secrets (`Authorization: Token`, `X-API-Key`, `xi-api-key` headers only).
- **RLS Consent & Ownership:** Tenant B blocked by PostgreSQL `FORCE ROW LEVEL SECURITY` from inspecting/revoking Tenant A `voice_consent_records`; stale fencing generations fail closed at `VoiceSessionManager`, `AudioStreamingPipeline`, `LiveKitVoiceEngineBridge`, and `PostgresSessionOwnershipValidator`.
- **No Silent Fallback or Mock Leakage:** `SpeechEngineRegistry` blocks unregistered mocks and unknown engines fail closed.
