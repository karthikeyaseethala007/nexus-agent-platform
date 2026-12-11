# Nexus Agent Platform — Phase 3C.4A: PostgreSQL Fencing and Consent Report

**Date:** `2026-11-27`  
**Scenario Covered:** Scenario F (`test_3c4a_scenarios_fg_postgres_fencing_consent_and_sfu_faults`)  
**Database Engine Verified:** Real local `PostgreSQL 16.16` (`127.0.0.1:5433`, DB `nexus_telephony`, unprivileged `nexus_app` runtime role `NOBYPASSRLS`)

---

## 1. Live SFU + Real PostgreSQL Fencing & Consent Verification

1. **Reservation Acquisition & Track Publication:** `worker-1` acquired `telephony_stream_reservations` (`fencing_generation=1`, `tenant_id="tenant_3c4a_fg"`), validated ownership via `PostgresSessionOwnershipValidator`, and published WebRTC `LocalAudioTrack` cleanly through `MediaEgressGate` (`pub_ok.completed == True`).
2. **Lease Takeover & Stale Worker Rejection:** Releasing generation `1` and acquiring generation `2` (`worker-2`) caused `worker-1` (`fencing_generation=1`) to immediately fail closed (`SpeechSessionOwnershipError`) on `push_inbound_audio` AND transitioned `MediaEgressGate` to closed (`sess.publication_gate.is_open == False`), blocking all further SFU audio publication.
3. **Consent Durability & Revocation:** Registered `VoiceConsentRecord` (`cons-3c4a`, `voice_id="cloned-fg"`) in `voice_consent_records` with `FORCE ROW LEVEL SECURITY`, atomically revoked it (`revoke_consent`), and verified subsequent `assert_valid` fails closed with `SpeechConsentError`.
