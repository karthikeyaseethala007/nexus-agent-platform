# Nexus Agent Platform — Phase 3C: VoiceStudio Security Review & Governance

**Retrieval Date:** `2026-11-27`  
**Upstream Reference:** `https://github.com/debpalash/VoiceStudio` (commit `a9c0b550ea1322f97cfc052632c8f0450b153794`, `v0.5.9-beta.9`)

---

## 1. Threat Model & Upstream Security Findings (Observed in Code)

1. **Loopback Auth Bypass (`backend/core/auth.py`, `docs/api-auth.md`):**
   - Loopback peers (`127.0.0.1`, `::1`, `localhost`) receive `PrincipalKind.LOOPBACK` with full `LOOPBACK_CAPABILITIES = {"consume", "admin", "native"}` unconditionally — **even when `OMNIVOICE_API_KEY` or a Share PIN is configured**.
   - Impact for Nexus: Any co-located agent, SSRF gadget, local subprocess, or unauthenticated HTTP proxy on the same host reaching `127.0.0.1:3900` gains **full admin + RCE-adjacent settings + profile cloning/deletion access** without credentials!
2. **Untrusted Client-Asserted Identity in MCP (`X-OmniVoice-Client-Id`):**
   - `docs/mcp.md` uses `X-OmniVoice-Client-Id` (e.g., `"claude-code"`, `"hermes"`) for per-agent voice binding. Any caller can spoof another agent's `X-OmniVoice-Client-Id`, and local HTTP callers can invoke `clone_voice` and `design_voice` (`POST /profiles`) without admin credentials.
   - Share PIN is a 6-digit HTTP consumption gate only (insufficient for multi-tenant server auth; also accepted via `?pin=<pin>` query string, which risks proxy/access-log leakage). Legacy `?api_key=` query channel exists on HTTP/MCP shim (`mcp_server.py:L716`) if used by legacy clients.
3. **Zero Native Multi-Tenant Isolation:**
   - `voice_profiles` SQLite schema, generation history (`/history`), and `VOICES_DIR` audio files share one global namespace per backend instance. There is no `tenant_id` column, PostgreSQL RLS, or cross-tenant ACL inside VoiceStudio.
4. **Local Artifact & Reference Recording Persistence:**
   - `/generate` persists generated WAVs to disk and `/history`; `/profiles` persists `ref_audio_path`, `locked_audio_path`, and `consent_audio_path` inside VoiceStudio's storage directory. Without Nexus-managed retention and scrub rules, PII voice prints and sensitive speech outputs accumulate indefinitely on disk.
5. **No Global Built-In Payload Size Cap Parity Across All Paths:**
   - `OpenAI` `/v1/audio/speech` limits `input` to `4096` chars, whereas `/generate` permits long multi-chunk text (`max_chunk_chars` splitting) and Voice Clone accepts clips up to 75s. Unbounded calls could exhaust unified RAM on 16 GiB hosts and starve co-located services.

---

## 2. Mandatory Nexus-Controlled Adapter Security Boundary (§5)

Because these limitations exist in VoiceStudio's single-user desktop architecture and we **do not modify upstream source**, Nexus must isolate VoiceStudio behind a hardened boundary before any non-evaluation use:

1. **Process & Network Isolation (Mandatory Loopback Bypass Mitigation):**
   - Run VoiceStudio ONLY inside an isolated container/network namespace (`OMNIVOICE_SERVER_MODE=1` + mandatory `OMNIVOICE_API_KEY` >= 32 bytes random secret; no Share PIN; no host loopback sharing) or over a private authenticated Unix-domain socket / dedicated internal virtual interface where callers **never** originate as `127.0.0.1` to VoiceStudio unless arriving from an authenticated Nexus sidecar proxy that holds the sole operator credential.
   - Never bind VoiceStudio to `0.0.0.0` on a LAN or public interface; prohibit `?api_key=` and `?pin=` query params in the Nexus adapter (`Authorization: Bearer` header only).
2. **Nexus-Enforced Tenant & Agent RBAC (Zero Client Trust):**
   - VoiceStudio receives **no** direct connections from tenants, browsers, CarrierMediaEdge, or untrusted MCP agents.
   - Nexus Control Plane / `VoiceStudioAdapter` checks OIDC/JWT tenant identity + agent config (`agent_id`, `tenant_id`) in PostgreSQL **before** forwarding any request.
   - Tenant profile namespace: Nexus stores a tenant-scoped Postgres mapping `(tenant_id, logical_voice_id) -> vs_profile_id` and blocks cross-tenant access fail-closed. Shared presets are explicitly marked `scope="SYSTEM_PUBLIC"`.
3. **Operation-Level Least Privilege:**
   - Business/voice agents: `TTS_GENERATION` and `TRANSCRIPTION` ONLY (on approved `voice_profile_id`s). **Blocked** from `VOICE_CLONING`, `VOICE_DESIGN` save, profile update/delete, history inspection, engine selection, and `/system/*`.
   - Admin/Studio operators only: `VOICE_CLONING`, `VOICE_DESIGN`, `/profiles/{id}` deletion, with every mutation recorded in Nexus's PostgreSQL audit log (`tenant_id`, `actor_id`, `action`, `profile_id`, `timestamp`).
4. **Input Validation, Resource Quotas & Concurrency Fencing:**
   - Enforce per-tenant & global concurrency semaphores (`<= 1` concurrent native MLX stream; configurable queue timeout `<= 5s`).
   - Enforce strict size/duration ceilings in Nexus before forwarding: text <= 4096 chars (real-time/HTTP) or tenant quota (batch), reference/transcription upload bytes <= 25 MiB, magic-byte/header validation (`RIFF/WAVE`, `PCM`, `FLAC`, `MP3`, `Ogg`), explicit connect + read timeouts (`30s` TTS, `120s` batch STT), and zero raw exception/path forwarding on failure.
5. **Fail-Closed Availability & Telemetry Redaction:**
   - If VoiceStudio backend is unreachable, unauthenticated, or returns `ModelLicenceNotAccepted` / unknown health state, `VoiceStudioAdapter` fails closed (`BACKEND_UNAVAILABLE` / `LICENSE_NOT_CLEARED`).
   - Never log input text if sensitive, reference audio, generated waveforms, `OMNIVOICE_API_KEY`, or internal file paths.
6. **Storage, Retention & Deletion:**
   - Store Nexus-approved reference audio & artifacts in encrypted, tenant-partitioned Nexus storage with bounded TTLs; propagate delete requests (`DELETE /profiles/{id}`, `/profiles/{id}/consent`, `/history/{id}`) atomically when a tenant revokes a voice profile.

---

## 3. Voice Consent, Provenance & Anti-Impersonation Governance (§9)

VoiceStudio upstream already includes partial building blocks (`/profiles/{id}/consent`, `/profiles/{id}/attestation`, AudioSeal watermarking via `services/watermark.py`), **but** upstream explicitly notes (`LICENSE-NOTICE.md`): *"no production model currently has the complete evidence needed"* and local UI consent checks do **not** verify identity or enforce multi-tenant legal compliance.

Therefore, Nexus requires the following mandatory controls prior to enabling any voice cloning:
1. **Explicit Speaker Authorization:** Signed consent artifact (`consent_record_id`, speaker legal name, scope, expiration) uploaded and verified out-of-band before `VOICE_CLONING` runs; minimum consent audio recording stored separately with SHA-256 hash.
2. **Recording Provenance & Anti-Impersonation Policy:** Attestation confirming reference clip ownership/rights; explicit policy prohibition blocking cloning of public figures, third parties without consent, or unverified uploaded clips.
3. **Tenant Ownership & Agent Access ACL:** Cloned `voice_profile_id` is strictly bound to one `tenant_id` and explicit allowlisted `agent_id`s.
4. **Separate Approval for Outbound PSTN/Telephony Calls:** Using any cloned voice on outbound Twilio/Exotel calls requires an additional `outbound_telephony_approved=True` compliance flag alongside Telecom compliance disclosure checks (`DLT` / AI disclosure policies).
5. **Revocation, Deletion & Retention:** Speaker or tenant admin revocation immediately disables `voice_profile_id` in Nexus RBAC (within 0ms of cache check) and triggers deletion of VoiceStudio profile + reference/consent clips + cached takes (`DELETE /profiles/{id}`, `DELETE /profiles/{id}/consent`, `DELETE /history/{id}`).
6. **Test Fixture Rule:** Local Phase 3C+ evaluation tests must use **synthetic tones/TTS or verified public-domain speech** only — never unconsented real-person voice recordings.
