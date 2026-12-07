# Nexus Local Demo Checklist

**Last Updated:** 2026-12-07
**Baseline Status:** Offline platform & Phase B hardening verified (`275 passed, 7 skipped` without Harness 2; `285 passed, 7 skipped` with Harness 2; Python `3.14.6` and Python `3.12.14`). Local PG16 scratch acceptance verified earlier (`34 passed`, `1 PASS` acceptance group).

---

## 1. Features Demonstrable Locally (With Verified Evidence)

| Feature / Capability | Test / Verification Evidence | Local Prerequisites |
|---|---|---|
| **Gated External Acceptance Harness (`Stage 3K`)** | `tests/test_stage3k_external_acceptance.py` + `tests/test_redis_isolation_guard.py` + `tests/test_postgres_isolation_guard.py` (`SELF-VERIFIED` offline); shows fail-closed `BLOCKED`/`exit_code=2` gating, UTC/Python/Git metadata, and secret redaction. | Python `.venv` (`PYTHONPATH=poc/voice-agent .venv/bin/python -m src.core.external_acceptance --prerequisites-only --json`). |
| **PostgreSQL 16 RLS, Tenant Isolation & Fault Injection (Local Scratch)** | Prior local PG16 scratch run (`34 passed` across 6 Postgres suites, `7 passed` live PG16 Phase 2C fault injection; `PASS (LOCAL SCRATCH, SELF-VERIFIED, SAME-AGENT DBA)`). Offline SQLite fault injection (`7 passed`). | Offline SQLite: none. Live scratch: Colima + cached `postgres:16-alpine` on `127.0.0.1:5433`, `nexus_integration_test` + `nexus_scratch_marker`, `NEXUS_ALLOW_DESTRUCTIVE_TEST_DB=1`. |
| **OIDC / JWKS RS256 Token Verification & Strict-Mode TLS Config** | `tests/test_phase_b_oidc_and_config_hardening.py` (`11 passed` offline via `httpx.MockTransport` + ephemeral RSA keys, `SELF-VERIFIED`); rejects `HS256`/`none`, non-canonical `tid`, repeated/insecure `sslmode`, `redis://`, and `http://` OIDC in strict mode. | None (runs offline with mocked HTTP transport and in-memory JTI store). |
| **Model Manager Retries, Guardrails & Streaming Settlement** | `tests/test_phase_b2_model_manager_hardening.py` (`9 passed` offline via `httpx.MockTransport`, `SELF-VERIFIED`); demonstrates 429 `Retry-After` & 5xx backoff, permanent 4xx no-retry, `execute_stream` budget reservation, `SETTLED` vs `UNKNOWN` reconciliation. | None (runs offline with `httpx.MockTransport` and `PricingCatalogue`). |
| **OCI KMS Boundary & AAD Enforcement (Mocked SDK)** | `tests/test_phase_b2_oci_kms_hardening.py` + `tests/test_stage3i2_config_recovery.py` (`SELF-VERIFIED`); demonstrates OCID/`allowed_key_ids` validation, `NEXUS_OCI_CONFIG_FILE` support, and AAD fail-closed behavior. | None (runs offline with mocked OCI SDK clients). |
| **Speech WebSocket Timeouts, Disconnects & Cleanup (Mocked WS)** | `tests/test_phase_b2_speech_ws_hardening.py` + `tests/test_speech_providers.py` (`SELF-VERIFIED`); demonstrates connect/send/recv timeouts, explicit `ConnectionClosed` propagation, and ElevenLabs EOS `interrupt()`. | None (runs offline with mocked WebSockets). |
| **Control-Plane API, Telephony Adapters & Media Worker Pipeline (Mocked/Offline)** | Platform-only offline baseline (`275 passed, 7 skipped` across `test_stage3f*`, `test_stage3g*`, `test_stage3h*`, `test_twilio*`, `test_exotel*`, `test_codecs_and_media_quality.py`, `SELF-VERIFIED`). | None (runs offline in `.venv`). |

---

## 2. Claims Strictly Excluded from Any Demo

Do **not** claim or imply any of the following until separately executed and verified:

1. **Production Readiness:** Nexus is **not** yet `FULL SYSTEM ACCEPTANCE — PRODUCTION READINESS VERIFIED`.
2. **Live External Integrations:**
   - Live **Redis** scratch or production acceptance (`BLOCKED` — no cached Redis container image on host).
   - Live **LiveKit SFU** browser/agent audio round-trip (`BLOCKED` — no cached LiveKit container image on host).
   - Live **OCI Vault / KMS** (`NOT_RUN` / `BLOCKED` — no live OCI tenancy/vault).
   - Live **OIDC / Keycloak** IdP (`NOT_RUN` / `BLOCKED` — no live IdP).
   - Live **OpenRouter** inference or **Deepgram / Cartesia / ElevenLabs** paid speech calls (`NOT_RUN` / `BLOCKED`).
3. **Production / Staging PostgreSQL:**
   - `pgvector` extension/vector search, PostgreSQL/PgBouncer TLS (`hostssl`), multi-node HA/failover, and automated backup/restore drills are **unimplemented / unverified** against staging or production.
4. **External Media Providers:**
   - External video/image/whisper adapters (`VideoProviderAdapter`, `ImageProviderAdapter`, `WhisperTranscriptionAdapter`) are `Protocol` definitions only (local FFmpeg/HyperFrames only).
5. **Independent Review of Phase C Changes:**
   - Phase C changes (`.gitignore`, `src/core/redis_guard.py`, `external_acceptance.py` Redis guard, and Phase C docs) are `SELF-VERIFIED` only until independently reviewed.
