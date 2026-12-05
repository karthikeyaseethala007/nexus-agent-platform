# Nexus Agent Platform — KMS, Envelope Encryption & `v1` -> `v2` Migration Architecture (Phase 3B.2 P0.2)

- **Decisions Enforced:** `DEC-002` (OCI Vault KMS behind provider-neutral `KMSProvider`), `DEC-004` (audited `v1` dual-read, `v2`-only writes).

## 1. 3-Tier Envelope Hierarchy
1. **Tier 1 (KMS Custody):** `KMSProvider` (`src/core/kms.py`) wraps/unwraps root Key Encryption Keys (KEKs). Staging/production uses `OCIVaultKMSProvider` (`instance_principal` / `workload_identity`); local dev/CI uses `LocalDevKMSProvider` (explicitly blocked if `ENVIRONMENT`/`NEXUS_ENV` is `staging` or `production`).
2. **Tier 2 (Multi-Version KEK Registry):** `nexus_kek_versions` persists KMS key IDs, wrapped KEK blobs, and states (`ACTIVE`, `RETIRED`, `REVOKED`). On worker startup (`bootstrap_keks_from_db=True`), `PostgresModelRepository` loads all `ACTIVE`/`RETIRED` KEKs via KMS and fails closed if any active key unwrap fails.
3. **Tier 3 (Canonical AAD DEK Encryption):** Tenant 256-bit DEKs encrypt model and telephony credentials via AES-256-GCM (`96-bit` CSPRNG nonces, format `nexcred:v2:<nonce_b64>:<ct_b64>`). Canonical AAD binds:
   `v2|tenant=<tenant_id>|domain=<model|telephony>|provider=<provider|carrier>|field=<api_key|auth_token>`

## 2. Telephony Credential Vault (`AUD-B-004`)
- `PostgresTelephonyRepository` stores encrypted `auth_token_encrypted` and `api_key_encrypted` in `telephony_tenant_credentials` alongside `wrapped_dek` and `kek_version`, leaving the legacy plaintext `api_key` column `NULL` on all writes.

## 3. Legacy `v1` -> `v2` Migration Procedure (`DEC-004`)
1. Existing `v1` ciphertexts (`nexcred:v1:...` without AAD) remain untouched in `nexus_telephony` until an explicitly reviewed migration window.
2. During transition (`NEXUS_ALLOW_LEGACY_V1_READ=true`), `decrypt_credential_with_status` logs `AUDIT: Reading legacy nexcred:v1 ciphertext` on each `v1` read while all new writes strictly emit `nexcred:v2`.
3. Once all pilot/staging tenants are rotated (`reencrypt_legacy_v1=True` in isolated batch maintenance), disable `NEXUS_ALLOW_LEGACY_V1_READ=false` (`LegacyCiphertextRejectedError`) before promoting staging to production.

## 4. Resumable KEK Rotation
- `rotate_master_kek_resumable` runs under `nexus_maintenance` using checkpointed transaction batches in `nexus_kek_rotation_jobs` and immutable audit records in `nexus_maintenance_audit_log`, preserving the previous valid wrapped DEK on interruption.
