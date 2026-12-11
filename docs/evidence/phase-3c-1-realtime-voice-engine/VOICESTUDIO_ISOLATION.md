# Nexus Agent Platform — Phase 3C.1: VoiceStudio Isolation Boundary Specification

**Source Module:** [`voicestudio_adapter.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/voicestudio_adapter.py)  
**Upstream Reference:** `https://github.com/debpalash/VoiceStudio` (commit `a9c0b550ea1322f97cfc052632c8f0450b153794`, `v0.5.9-beta.9`, Phase 3C evaluation `2026-11-27`)

---

## 1. Architectural Separation Decision

- **No Fork:** Upstream VoiceStudio is preserved unmodified as an optional external studio and offline speech service.
- **Disabled by Default:** `VoiceStudioAdapterConfig.enabled` defaults to `False`. Any call while disabled fails closed with `SpeechProviderFailureError`.
- **Blocked from Live Telephony:** `allow_live_calls` defaults to `False` and `VoiceStudioAdapterConfig` rejects `allow_live_calls=True` unless `realtime_gate_passed=True`. Furthermore, `generate_offline_speech(..., is_live_call=True)` raises `SpeechLicenseBlockedError`.

---

## 2. Threat Mitigations Implemented in `VoiceStudioCompatibilityAdapter`

1. **Loopback Privilege Escalation Prevention:**
   - Phase 3C source analysis verified VoiceStudio grants full `LOOPBACK` capability (`admin` + `native` + `consume`) to `127.0.0.1`, `::1`, and `localhost` even when `OMNIVOICE_API_KEY` is configured.
   - `VoiceStudioAdapterConfig` validates `base_url` with `ipaddress` + hostname inspection and **rejects direct loopback URLs** when `require_isolated_proxy=True` (the default). Production/staging or R&D sandbox deployments must place VoiceStudio inside an isolated network namespace (`OMNIVOICE_SERVER_MODE=1` + `>=32`-char `OMNIVOICE_API_KEY`) behind a dedicated Nexus-owned authenticated proxy/sidecar.
2. **Credential Hygiene & Query-String Prohibition:**
   - `base_url` rejects URL query parameters (`?api_key=`, `?pin=`).
   - `_assert_ready()` rejects missing or `< 32`-character API credentials fail-closed.
   - Auth credentials are passed exclusively via `Authorization: Bearer <token>` HTTP headers (never query params and never logged).
3. **Tenant Identity & Least-Privilege Operation Control:**
   - `VoiceStudioOperation.OFFLINE_TTS` and `OFFLINE_TRANSCRIBE` are permitted to authorized tenant workflows only with tenant-prefixed profile identifiers (`"{tenant_id}:{voice_id}"`) and explicit license clearance (`commercial_license_status` must not be `RESTRICTED`, `UNKNOWN`, or `REJECTED`).
   - `VoiceStudioOperation.VOICE_CLONE`, `VOICE_DESIGN`, and `ADMIN_SYSTEM` **always** require `is_admin_principal=True` and reject ordinary agents with `SpeechUnauthorizedError`.
   - `clone_voice_admin(...)` additionally requires a valid, non-revoked `VoiceConsentRecord` bound to the same `(tenant_id, voice_id)` inside `VoiceConsentRegistry`.
4. **Payload Bounds, Concurrency Caps & Error Normalization:**
   - Enforces `max_text_chars <= 4096`, `max_upload_bytes <= 25 MiB`, `request_timeout_sec <= 120s`, and bounded adapter concurrency (`max_concurrent_requests`, default `1` matching upstream `_native_pcm_lock` behavior).
   - Maps upstream `429`/`503` -> `SpeechBackpressureError`, `408`/`504` -> `SpeechTimeoutError`, `>=400` -> `SpeechProviderFailureError` (without leaking internal stack traces or raw upstream filesystem paths).

---

## 3. Isolated Test Coverage

Verified in [`test_phase3c1_voice_engine.py`](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c1_voice_engine.py) (`test_voicestudio_isolation_adapter_boundaries`) using an injected in-memory async transport callback (zero network sockets, zero VoiceStudio installation):
- Direct `http://127.0.0.1:3900` rejected at config construction.
- Disabled-by-default adapter fails closed.
- `RESTRICTED` license blocks execution even when enabled on isolated endpoint.
- `is_live_call=True` blocked even when cleared for internal R&D offline calls.
- Non-admin principal blocked from `clone_voice_admin`.
- Approved offline TTS sends `Authorization: Bearer ...` header cleanly with zero URL query secrets.
