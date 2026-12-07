# External Acceptance Owners & Readiness Matrix

**Status:** Pending External Infrastructure / Credential Provisioning
**Last Updated:** 2026-12-07

> All owners are currently `UNASSIGNED`. No names, contacts, credentials, OCIDs, or live URLs are invented in this document.

---

## 1. Acceptance Group Owner Matrix

| Acceptance Group | Owner | Target Command / Gate | Required Prerequisites (Redacted) | Evidence to Collect | Completion Criteria |
|---|---|---|---|---|---|
| **OCI KMS** (`oci-kms`) | `UNASSIGNED` | `python -m src.core.external_acceptance --group oci-kms --json` | `NEXUS_KMS_BACKEND=oci_vault`; `NEXUS_OCI_VAULT_ID` (`ocid1.*`); `NEXUS_OCI_KMS_KEY_ID` (`ocid1.*`); `NEXUS_OCI_KMS_CRYPTO_ENDPOINT` (`https://...`); `NEXUS_OCI_KMS_MGMT_ENDPOINT` (`https://...`); OCI auth (`NEXUS_OCI_CONFIG_FILE` / instance principal / workload identity). | Redacted JSON harness output (`status=PASS`, `exit_code=0`), `OCIVaultKMSProvider.health_check()`, `OCIVaultSecretProvider.check_vault_access()`, `generate_data_key` / `wrap_key` / `unwrap_key` round-trip with AAD. | `oci-kms` group reports `PASS` (`exit_code=0`), zero plaintext secrets in logs/output, AAD mismatch fails closed. |
| **OIDC** (`oidc`) | `UNASSIGNED` | `python -m src.core.external_acceptance --group oidc --json` | `NEXUS_OIDC_ISSUER` (`https://...`); `NEXUS_OIDC_JWKS_URL` (`https://...`); `NEXUS_OIDC_ALLOWED_ALGORITHMS=RS256`; Redis JTI store (`NEXUS_REDIS_TEST_URL` or staging `NEXUS_REDIS_URL` per environment). | Redacted JSON harness output (`status=PASS`), live JWKS fetch (`>= 1` signing key with `kid`), valid `RS256` token verification, `HS256`/`none` rejection, `tenant_id` claim enforcement, JTI revocation check. | `oidc` group reports `PASS`, live JWKS keys resolve without `http://` or `HS*` fallback, revoked `jti` fails closed. |
| **Model Manager** (`model-manager`) | `UNASSIGNED` | `python -m src.core.external_acceptance --group model-manager --json` | `NEXUS_DB_RUNTIME_URL` (`nexus_app` least-privilege DSN with TLS); OCI KMS prerequisites (`oci-kms`); encrypted `__nexus_central__` OpenRouter credential row in PostgreSQL. | Redacted JSON harness output (`status=PASS`), `__nexus_central__` credential decryption via OCI KMS, `OpenRouterAdapter.fetch_models_catalogue()`, guarded chat/stream budget reservation & `SETTLED` / `UNKNOWN` reconciliation. | `model-manager` group reports `PASS`, credential decrypts without fallback master key, budget guardrails reconcile cleanly. |
| **Media Providers** (`media-providers`) | `UNASSIGNED` | `python -m src.core.external_acceptance --group media-providers --allow-paid-provider-calls --json` | Explicit `--allow-paid-provider-calls` authorization; valid provider API key (`DEEPGRAM_API_KEY`, `CARTESIA_API_KEY`, `ELEVENLABS_API_KEY`, `OPENROUTER_API_KEY`, or `OPENAI_API_KEY`). | Redacted JSON harness output (`status=PASS`), WebSocket/API handshake verification, bounded timeout & clean disconnect handling, credit/duration cap enforcement. | `media-providers` group reports `PASS` with explicit paid opt-in, zero leaked API keys, clean resource closure. |
| **Production / Staging PostgreSQL** (`postgres` prod-readiness) | `UNASSIGNED` | DBA production-readiness review + staging migration/smoke verification | Dedicated non-scratch staging/prod PostgreSQL 16 + `pgvector` instance, TLS certs, PgBouncer (`pool_mode=transaction`), `nexus_admin` / `nexus_app` / `nexus_maintenance` roles, OCI Object Storage backup bucket. | Signed 10-item DBA checklist (below), `sslmode=verify-full` / `require` verification, `pgvector` extension & index verification, WAL/backup restore drill log, HA failover drill log, RLS isolation check. | All 10 DBA production-readiness items verified `PASS` with no unclosed security findings. |

---

## 2. Production / Staging PostgreSQL Specific Requirements

1. **TLS Enforcement:**
   - Enable `ssl = on` with valid server certificate/key in PostgreSQL and `client_tls_sslmode` / `server_tls_sslmode` in PgBouncer.
   - Replace `host` with `hostssl` in `pg_hba.conf`.
   - Enforce `sslmode=require` (or `verify-ca` / `verify-full` with `sslrootcert`) in `NEXUS_DB_RUNTIME_URL` and `NEXUS_DB_MAINTENANCE_URL` (validated by `src/core/config_schema.py`).
2. **`pgvector` Extension & Schema:**
   - Provision `pgvector`-enabled PostgreSQL 16 (replace `postgres:16.4-alpine` in compose/infra).
   - Add explicit, migration-governed `CREATE EXTENSION IF NOT EXISTS vector;` and vector column/index DDL in `schema_migrations.py`, and wire `Mem0Adapter` (`pgvector_configured=True`).
3. **HA & Failover:**
   - Replace single-node container with managed/replicated PostgreSQL (`oci_psql_db_system` or primary + streaming standby with automated failover) and verify application/PgBouncer reconnect behavior.
4. **Backup & Restore:**
   - Implement automated `pg_dump -Fc` + WAL archiving (`archive_mode = on`, `archive_command`) targeting encrypted OCI Object Storage (`oci_objectstorage_bucket.pg_encrypted_backups`), and execute a documented point-in-time restore drill.
5. **Role Hardening & Pooling:**
   - Provision `nexus_admin` explicitly and avoid requiring `rolsuper = true` for routine schema migrations where non-superuser owner privileges suffice.
   - Align `ConnectionPool` `max_size` across replicas with PgBouncer `default_pool_size` (`prepare_threshold=None` and `ConnectionPool.check_connection` already implemented in Phase B).
   - Maintain `FORCE ROW LEVEL SECURITY` on all 21 tenant tables and PgBouncer `DISCARD ALL`.

---

## 3. Standard Request Messages (Templates)

### Request: OCI KMS & Vault Access
> Please provision or grant access to the staging/acceptance OCI Vault & KMS key (`NEXUS_OCI_VAULT_ID`, `NEXUS_OCI_KMS_KEY_ID`, `NEXUS_OCI_KMS_CRYPTO_ENDPOINT`, `NEXUS_OCI_KMS_MGMT_ENDPOINT`) and confirm the approved OCI auth mode (`instance_principal`, `workload_identity`, or `NEXUS_OCI_CONFIG_FILE`) so we can run `external_acceptance --group oci-kms --json` and collect redacted verification evidence.

### Request: OIDC IdP (Keycloak) Endpoints
> Please provide the staging/acceptance HTTPS OIDC issuer (`NEXUS_OIDC_ISSUER`) and JWKS endpoint (`NEXUS_OIDC_JWKS_URL`) configured for `RS256` and the canonical `tenant_id` claim so we can run `external_acceptance --group oidc --json` and verify live JWKS key resolution and token validation.

### Request: Model Manager & Paid Media Provider Opt-In
> Please confirm authorization and inject the non-production acceptance credentials for `model-manager` (encrypted `__nexus_central__` OpenRouter credential + `NEXUS_DB_RUNTIME_URL` + OCI KMS) and/or `media-providers` (`DEEPGRAM_API_KEY`, `CARTESIA_API_KEY`, `ELEVENLABS_API_KEY` with explicit `--allow-paid-provider-calls` budget cap) for bounded smoke acceptance.

### Request: Production / Staging PostgreSQL DBA Sign-Off
> Please schedule staging/production PostgreSQL readiness verification covering TLS (`hostssl`, `sslmode=require`/`verify-full`), `pgvector` extension/index provisioning, HA failover, encrypted backup + restore drill, and `nexus_admin` / `nexus_app` / `nexus_maintenance` role hardening.
