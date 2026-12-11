# Nexus Agent Platform — Phase 3C.1: Security Review & Threat Mitigation

**Date:** `2026-11-27`  
**Controls Reused From Nexus Core:** [`auth.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/auth.py), [`kms.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/kms.py), [`security.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/security.py), [`observability.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/observability.py)

---

## 1. Reuse of Nexus Security Architecture (§7)

Phase 3C.1 introduces **zero** independent identity providers or separate cryptography stacks:
- **Principal & Tenant Identity:** Relies on Nexus `AuthenticatedPrincipal` / OIDC RS256 + Redis `jti` revocation ([`auth.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/auth.py)).
- **Encrypted Credentials & Tenant-Scoped Secrets:** Tenant and service credentials remain encrypted via [`kms.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/kms.py) (`OCIVaultKMSProvider` in staging/prod, never plaintext static secrets).
- **Redaction Helpers:** [`observability.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/observability.py) delegates directly to `VoiceSecurityValidator.redact_pii`, `scrub_sensitive_string`, `sanitize_telemetry_value`, `sanitize_tenant_id`, and `hash_pii`.

---

## 2. Security Controls Matrix (§7 Coverage)

| Security Requirement | Design & Implemented Control | Source / Verification |
| :--- | :--- | :--- |
| **Service-to-service auth** | VoiceStudio requires `Authorization: Bearer <secret>` (`len >= 32`); rejects missing credentials and URL query auth (`?api_key=`, `?pin=`). Nexus worker auth preserves Bearer/fencing generation checks. | [`voicestudio_adapter.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/voicestudio_adapter.py) |
| **Tenant identity propagation** | Every frame, STT result, TTS request, session state, consent record, and metric carries immutable `tenant_id`; `VoiceSessionManager` keys sessions by `(tenant_id, session_id)` + `_session_tenant_index` rejecting cross-tenant lookups/enqueues with `SpeechUnauthorizedError`. | [`contracts.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/contracts.py), [`session_manager.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/session_manager.py) |
| **Least-privilege engine permissions** | Ordinary agents limited to `OFFLINE_TTS` / `OFFLINE_TRANSCRIBE` on approved non-admin routes; `VOICE_CLONE`, `VOICE_DESIGN`, `ADMIN_SYSTEM` require `is_admin_principal=True`. | `VoiceStudioCompatibilityAdapter._authorize_operation` |
| **Network isolation for VoiceStudio** | `VoiceStudioAdapterConfig` rejects `127.0.0.1`, `::1`, and `localhost` when `require_isolated_proxy=True` so callers cannot trigger VoiceStudio's `LOOPBACK_CAPABILITIES` bypass. Must deploy behind private network namespace (`OMNIVOICE_SERVER_MODE=1`). | `VoiceStudioAdapterConfig._validate_boundary` |
| **No direct public/browser/carrier access to speech-engine admin APIs** | External browser and carrier sockets connect strictly to LiveKit SFU / CarrierMediaEdge (`carrier_edge.py`); backend speech engines sit strictly behind Nexus private network boundaries. | Architectural policy + existing Phase 3B CarrierMediaEdge |
| **Encrypted credentials & tenant-scoped config** | Credentials supplied dynamically via `api_key_provider` (backed by Nexus KMS/ModelManager); `SpeechUsageMetrics` never includes secret tokens or DSNs. | [`kms.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/kms.py), `VoiceStudioCompatibilityAdapter` |
| **Bounded input sizes & execution times** | `AudioInputFrame <= 65536 B`, `AudioOutputFrame <= 262144 B`, `SpeechGenerationRequest.text <= 4096` chars, `max_upload_bytes <= 25 MiB`, bounded `asyncio.Queue`, explicit `stt_timeout_ms` / `tts_timeout_ms` / `request_timeout_sec`. | [`contracts.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/contracts.py) |
| **Per-tenant & global concurrency limits** | `VoiceSessionManager` enforces `max_concurrent_sessions_per_tenant` and `max_concurrent_sessions_global`; `VoiceStudioCompatibilityAdapter` enforces `max_concurrent_requests` raising `SpeechBackpressureError`. | [`session_manager.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/session_manager.py) |
| **Voice consent records & revocation** | `VoiceConsentRegistry` binds `(tenant_id, consent_record_id, voice_id)` + `speaker_attestation_hash`; `revoke_consent()` blocks subsequent cloned synthesis immediately; `outbound_telephony_approved` gate protects PSTN use. | `VoiceConsentRegistry`, tested in `test_voice_consent_enforcement_and_revocation` |
| **Voice cloning restricted to admins** | `clone_voice_admin()` enforces both `is_admin_principal=True` AND non-revoked consent provenance before transport dispatch. | `VoiceStudioCompatibilityAdapter.clone_voice_admin` |
| **Secure deletion & retention policy** | `VoiceEngineConfig.retention_ttl_seconds` defaults to `0` (zero retention). `VoiceSessionManager.close_session()` drains and clears input/output frame queues and `transcript_history` immediately on teardown. Future VoiceStudio artifact cleanup must issue atomic `DELETE /profiles/{id}`, `/consent`, and `/history/{id}` on revocation/TTL expiry. | `VoiceSessionManager.close_session`, `VoiceEngineConfig` |
| **PII redaction in logs & telemetry** | `redact_transcript_for_telemetry()` & `safe_voice_log_payload()` scrub emails, SSNs, cards, Aadhaar, URLs/DSNs, Bearer tokens, API keys, and replace raw `bytes` audio buffers with `[REDACTED_AUDIO_BYTES:<len>]`. | [`observability.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/observability.py) |
| **Fail-closed on auth or ownership uncertainty** | Missing/stale `ownership_validator(session_id, fencing_generation)` or validator exception raises `SpeechSessionOwnershipError`; disabled adapter, unapproved mock, missing consent, or unknown engine raises fail-closed exceptions with zero fallback. | `VoiceSessionManager`, `SpeechEngineRegistry` |

---

## 3. Residual Hardening Required Before Phase 3C.2/Staging

1. **PostgreSQL Durable Storage for `VoiceConsentRegistry` & Distributed Ownership Wiring:** Current Phase 3C.1 `VoiceConsentRegistry` and `ownership_validator` hook operate cleanly in isolated unit tests; Phase 3C.2 must wire them into Nexus PostgreSQL RLS tables and `lease_fencing` queries.
2. **Encrypted Ephemeral Disk Scrubbing for Any Future Local Adapter:** If VoiceStudio runs even in isolated R&D, mount its `VOICES_DIR` and output take cache on encrypted ephemeral storage with scheduled/event-driven pruning matching `retention_ttl_seconds`.
