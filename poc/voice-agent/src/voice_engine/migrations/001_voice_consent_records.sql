-- Phase 3C.2 Additive Migration: Durable Tenant-Isolated Voice Consent Records
-- Preserves all existing Phase 3A/3B tables and policies unchanged.
-- Stores metadata and hashes only (never plaintext voice biometrics or reference audio).

CREATE TABLE IF NOT EXISTS voice_consent_records (
    tenant_id VARCHAR(64) NOT NULL,
    consent_record_id VARCHAR(128) NOT NULL,
    voice_id VARCHAR(128) NOT NULL,
    speaker_attestation_hash VARCHAR(128) NOT NULL,
    granted_by_principal_id VARCHAR(128) NOT NULL,
    consent_scope VARCHAR(64) NOT NULL DEFAULT 'internal_r_and_d',
    outbound_telephony_approved BOOLEAN NOT NULL DEFAULT FALSE,
    created_at DOUBLE PRECISION NOT NULL,
    revoked BOOLEAN NOT NULL DEFAULT FALSE,
    revoked_at DOUBLE PRECISION,
    audit_correlation_id VARCHAR(128) NOT NULL,
    PRIMARY KEY (tenant_id, consent_record_id)
);

CREATE INDEX IF NOT EXISTS idx_voice_consent_voice_lookup
    ON voice_consent_records (tenant_id, voice_id, revoked);

ALTER TABLE voice_consent_records ENABLE ROW LEVEL SECURITY;
ALTER TABLE voice_consent_records FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS tenant_isolation_voice_consent_policy ON voice_consent_records;
CREATE POLICY tenant_isolation_voice_consent_policy ON voice_consent_records
    FOR ALL USING (tenant_id = current_setting('app.current_tenant_id', true));

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'nexus_app') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON voice_consent_records TO nexus_app;
    END IF;
END $$;
