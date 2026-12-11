# Nexus Agent Platform — Phase 3C.2: PostgreSQL Persistence & RLS Report

**Source Modules:**  
- Additive SQL DDL: [`001_voice_consent_records.sql`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/migrations/001_voice_consent_records.sql)  
- Python Repository & Validator: [`postgres_persistence.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/voice_engine/postgres_persistence.py)

---

## 1. Evidence Classification Summary

- **Implemented:** Additive `voice_consent_records` table + `FORCE ROW LEVEL SECURITY`, parameterized `PostgresVoiceConsentRepository`, and `PostgresSessionOwnershipValidator` bridged to Nexus `telephony_stream_reservations`.
- **Unit-tested:** Fail-closed broken-DB handling verified with injected `BrokenRepo`.
- **Integration-tested:** **Verified directly against local PostgreSQL `16.16`** (`127.0.0.1:5433`, DB `nexus_telephony`) using `nexus_admin` for DDL and unprivileged `nexus_app` (`NOBYPASSRLS`) for runtime RLS queries (`2 passed` in [`test_phase3c2_postgres_persistence.py`](file:///Users/karthikeya.s/Documents/agent/tests/test_phase3c2_postgres_persistence.py)).
- **Mocked:** Only DB-outage fault injection (`BrokenRepo`) used a mock repo object.
- **Not tested / Requires external approval:** Production/staging database migrations (explicitly prohibited in Phase 3C.2).

---

## 2. Durable Schema, RLS & Fencing Design (§7)

### D1. `voice_consent_records` (`001_voice_consent_records.sql`)
- **Fields:** `tenant_id`, `consent_record_id`, `voice_id`, `speaker_attestation_hash`, `granted_by_principal_id`, `consent_scope`, `outbound_telephony_approved`, `created_at`, `revoked`, `revoked_at`, `audit_correlation_id`.
- **Privacy:** Stores hashes (`speaker_attestation_hash`) and metadata only — zero plaintext biometrics or raw audio.
- **RLS Isolation:** `ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY` with policy `tenant_id = current_setting('app.current_tenant_id', true)`. Verified via `verify_runtime_identity(conn)` that queries execute strictly as non-superuser `nexus_app`.
- **Atomic Revocation & Persistence:** Verified that a fresh `PostgresVoiceConsentRepository` instance reads persisted consent across lifecycle boundaries, enforces `outbound_telephony_approved`, blocks Tenant B from viewing/validating/revoking Tenant A records, and atomically invalidates consent on `revoke_consent()`.

### D2. `PostgresSessionOwnershipValidator`
- Delegates `VoiceSessionManager.ownership_validator(session_id, expected_generation)` directly to `PostgresTelephonyRepository.validate_stream_ownership(...)` querying `telephony_stream_reservations`.
- Verified end-to-end against PostgreSQL 16.16: Generation `1` succeeds for `worker-1`; after release + re-acquisition by `worker-2` (generation `> 1`), stale generation `1` fails closed (`False`), new generation passes (`True`), and DB outages fail closed (`False`).
