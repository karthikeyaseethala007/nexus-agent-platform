# External Acceptance Owners & Readiness Matrix

**Status:** Pending External Infrastructure, Credentials, Compliance Sign-Off & Independent Review
**Last Updated:** 2026-12-08

> **Solo-Maintainer Ownership Model:** Nexus is built and maintained by a single **Project Maintainer** (no personal identity details are invented in this document). The Project Maintainer is the sole internal owner of engineering, implementation, local testing, configuration, and acceptance coordination, and may fulfill the OCI, IdP, DBA, Provider, and Engineering/Product operational roles wherever authorized access and credentials are available. Release blockers are **missing infrastructure, credentials, authorizations, live test evidence, formal compliance approval, and independent security review** — never headcount. The **Independent Security Reviewer** cannot be self-certified by the Project Maintainer.

---

## 1. Acceptance Group Responsibility Matrix

| Acceptance Group | Role Responsibility | Target Command / Gate | Required Prerequisites (Redacted) | Evidence to Collect | Completion Criteria |
|---|---|---|---|---|---|
| **OCI KMS** (`oci-kms`) | Project Maintainer *(with authorized OCI access)* | `python -m src.core.external_acceptance --group oci-kms --json` | `NEXUS_KMS_BACKEND=oci_vault`; `NEXUS_OCI_VAULT_ID` (`ocid1.*`); `NEXUS_OCI_KMS_KEY_ID` (`ocid1.*`); `NEXUS_OCI_KMS_CRYPTO_ENDPOINT` (`https://...`); `NEXUS_OCI_KMS_MGMT_ENDPOINT` (`https://...`); OCI auth (`NEXUS_OCI_CONFIG_FILE` / instance principal / workload identity). | Redacted JSON harness output (`status=PASS`, `exit_code=0`), `OCIVaultKMSProvider.health_check()`, `OCIVaultSecretProvider.check_vault_access()`, `generate_data_key` / `wrap_key` / `unwrap_key` round-trip with AAD. | `oci-kms` group reports `PASS` (`exit_code=0`), zero plaintext secrets in logs/output, AAD mismatch fails closed. |
| **OIDC** (`oidc`) | Project Maintainer *(with authorized IdP access)* | `python -m src.core.external_acceptance --group oidc --json` | `NEXUS_OIDC_ISSUER` (`https://...`); `NEXUS_OIDC_JWKS_URL` (`https://...`); `NEXUS_OIDC_ALLOWED_ALGORITHMS=RS256`; Redis JTI store (`NEXUS_REDIS_TEST_URL` or staging `NEXUS_REDIS_URL` per environment). | Redacted JSON harness output (`status=PASS`), live JWKS fetch (`>= 1` signing key with `kid`), valid `RS256` token verification, `HS256`/`none` rejection, `tenant_id` claim enforcement, JTI revocation check. | `oidc` group reports `PASS`, live JWKS keys resolve without `http://` or `HS*` fallback, revoked `jti` fails closed. |
| **Model Manager** (`model-manager`) | Project Maintainer *(with authorized DB, OCI KMS & central credential access)* | `python -m src.core.external_acceptance --group model-manager --json` | `NEXUS_DB_RUNTIME_URL` (`nexus_app` least-privilege DSN with TLS); OCI KMS prerequisites (`oci-kms`); encrypted `__nexus_central__` OpenRouter credential row in PostgreSQL. | Redacted JSON harness output (`status=PASS`), `__nexus_central__` credential decryption via OCI KMS, `OpenRouterAdapter.fetch_models_catalogue()`, guarded chat/stream budget reservation & `SETTLED` / `UNKNOWN` reconciliation. | `model-manager` group reports `PASS`, credential decrypts without fallback master key, budget guardrails reconcile cleanly. |
| **Media Providers** (`media-providers`) | Project Maintainer *(with explicit paid-call authorization & bounded keys)* | `python -m src.core.external_acceptance --group media-providers --allow-paid-provider-calls --json` | Explicit `--allow-paid-provider-calls` authorization; valid provider API key (`DEEPGRAM_API_KEY`, `CARTESIA_API_KEY`, `ELEVENLABS_API_KEY`, `OPENROUTER_API_KEY`, or `OPENAI_API_KEY`). | Redacted JSON harness output (`status=PASS`), WebSocket/API handshake verification, bounded timeout & clean disconnect handling, credit/duration cap enforcement. | `media-providers` group reports `PASS` with explicit paid opt-in, zero leaked API keys, clean resource closure. |
| **Production / Staging PostgreSQL** (`postgres` prod-readiness) | Project Maintainer *(for authorized DB admin)* | DB readiness review + staging migration/smoke verification | Dedicated non-scratch staging/prod PostgreSQL 16 + `pgvector` instance, TLS certs, PgBouncer (`pool_mode=transaction`), `nexus_admin` / `nexus_app` / `nexus_maintenance` roles, OCI Object Storage backup bucket. | Signed 10-item DBA checklist (below), `sslmode=verify-full` / `require` verification, `pgvector` extension & index verification, WAL/backup restore drill log, HA failover drill log, RLS isolation check. | All 10 PostgreSQL production-readiness items verified `PASS` with no unclosed security findings. |
| **LiveKit Real Audio & Disclosure** (`livekit`) | Project Maintainer *(internal engineering/product)* + Formal Compliance Sign-Off | `NEXUS_ACCEPTANCE_LIVE_SFU=1 NEXUS_ACCEPTANCE_REAL_AUDIO=1 python -m src.core.external_acceptance --group livekit --json` + compliance sign-off | Running LiveKit SFU + token server (`LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`), native host audio, formal compliance approval for deferred `disclosure_message` timing. | Redacted JSON harness output (`livekit_mock_mode=PASS`, `livekit_audible_audio=PASS`), peak `> 0` audio & 30 ms / 120 ms latency logs, formal disclosure compliance approval. | Both `livekit` checks `PASS` on native host and recording-disclosure behavior formally approved. |
| **Independent Security Review** (`d1fb2c0..81c9f7e` + workspace) | **External / Independent Reviewer** *(cannot be self-certified by Project Maintainer)* | Read-only security audit of `INDEPENDENT_REVIEW_REQUEST.md` (Groups B–F) | Assigned independent reviewer (separate from Project Maintainer); access to git range `d1fb2c0..81c9f7e` and `git diff`. | Written security review sign-off covering Groups B–E, pre-disclosure consent gating, and Phase 1 voice consolidation boundaries. | Zero unresolved Critical/High findings; explicit disposition to tag/promote release candidate. |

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

---

## 4. Security Restrictions & Explicit Approval Gates (All Owners)

1. **Secret Hygiene:** Never commit, paste, or log plaintext passwords, API keys, private keys, JWT signing secrets, or raw DB URLs with credentials. All external acceptance runs must inject credentials via Vault/runtime env and capture redacted `--json` output only.
2. **Destructive-Test Guardrails:** `NEXUS_ALLOW_DESTRUCTIVE_TEST_DB=1` and `NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS=1` are strictly restricted to isolated ephemeral scratch instances (`127.0.0.1:5433` / `127.0.0.1:16379` with scratch marker validation) and **must never** be set against staging or production.
3. **Explicit Approval Before Execution:**
   - **Paid Provider Calls:** `media-providers` requires explicit Provider Administrator approval and `--allow-paid-provider-calls`.
   - **Staging/Prod Infra & Schema Mutations:** Require explicit DBA / OCI Admin / IdP Admin sign-off prior to execution.
   - **Live Audio & Compliance:** Require Engineering Lead + Product/Compliance Owner approval for `NEXUS_ACCEPTANCE_REAL_AUDIO=1` and disclosure timing sign-off.
   - **Release Promotion:** Requires Independent Security Reviewer sign-off on `d1fb2c0..81c9f7e` and current workspace changes.

---

## 5. Seven-Group Acceptance Governance & Approval Matrix

No infrastructure-dependent acceptance may execute unless: (a) the required isolated acceptance environment is available, (b) required configuration and credentials are supplied via Vault/env (never in git), (c) rollback considerations are reviewed, and (d) any required formal authorization (paid calls, real audio, destructive scratch opt-in) is explicitly set.

| Group | Current Status | Execution Responsibility | Permitted Execution Conditions | Rollback / Recovery |
|---|---|---|---|---|
| `postgres` | **BLOCKED** *(infra/creds)* | Project Maintainer *(authorized DB admin)* | Isolated scratch (`127.0.0.1:5433`, `nexus_integration_test`, `nexus_scratch_marker`, `NEXUS_ALLOW_DESTRUCTIVE_TEST_DB=1`) or approved staging non-destructive verification | Drop/recreate scratch DB; staging requires pre-run snapshot/backup |
| `redis` | **BLOCKED** *(infra/creds)* | Project Maintainer *(authorized Redis/ops)* | Isolated scratch (`127.0.0.1:16379`, `nexus:scratch_marker`, `NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS=1`) or `--redis-mode readonly` (`PING`/`EXISTS` only) | Flush scratch instance; `readonly` mode is non-mutating |
| `oci-kms` | **BLOCKED** *(infra/creds)* | Project Maintainer *(authorized OCI access)* | `NEXUS_KMS_BACKEND=oci_vault`, valid OCIDs/HTTPS endpoints, authorized OCI identity | Non-mutating key health/wrap-unwrap test; revert IAM policy if mis-scoped |
| `oidc` | **BLOCKED** *(infra/creds)* | Project Maintainer *(authorized IdP access)* | HTTPS `NEXUS_OIDC_ISSUER` & `NEXUS_OIDC_JWKS_URL`, `RS256` only, `NEXUS_REDIS_URL` | Non-mutating JWKS/token check; revoke test `jti` if issued |
| `model-manager` | **BLOCKED** *(infra/creds)* | Project Maintainer *(authorized DB + OCI KMS)* | `NEXUS_DB_RUNTIME_URL` + `oci-kms` satisfied + encrypted `__nexus_central__` row | Read/decrypt check; ledger reservations reconcile fail-closed |
| `livekit` | **BLOCKED** *(infra/compliance)* | Project Maintainer *(internal)* + Formal Compliance Gate | Running LiveKit SFU + token server, `LIVEKIT_*` creds, `NEXUS_ACCEPTANCE_LIVE_SFU=1` (and `NEXUS_ACCEPTANCE_REAL_AUDIO=1` for audible check) | Stop SFU/token processes; tear down test room |
| `media-providers` | **BLOCKED** *(paid opt-in/keys)* | Project Maintainer *(authorized provider budget)* | Explicit `--allow-paid-provider-calls` + bounded API key + budget cap | Revoke/rotate canary key; inspect usage ledger |

---

## 6. Live Audio & Recording-Disclosure Compliance Procedure (`NEXUS_ACCEPTANCE_REAL_AUDIO=1`)

1. **Prerequisites:** Running LiveKit SFU + token server (`LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`), `NEXUS_ACCEPTANCE_LIVE_SFU=1`, `NEXUS_ACCEPTANCE_REAL_AUDIO=1`, native host audio (non-mock TTS/tone), and explicit **Engineering Lead + Product/Compliance Owner** approval.
2. **Procedure:** Execute `NEXUS_ACCEPTANCE_LIVE_SFU=1 NEXUS_ACCEPTANCE_REAL_AUDIO=1 python -m src.core.external_acceptance --group livekit --json` and native-host latency benchmark harness.
3. **Verification Criteria (Cannot Be Claimed from Mocked/Offline Tests):**
   - Audible LiveKit agent roundtrip (`livekit_audible_audio=PASS`, peak audio `> 0`).
   - Deferred `disclosure_message` plays only after caller track subscription, and inbound audio frames arriving pre-disclosure are discarded (never buffered/replayed into STT/LLM).
   - Recording consent state remains independently enforced after disclosure.
   - Barge-in / DataChannel interrupt achieves target native-host interrupt-to-silence latency (`30 ms` / `120 ms` benchmarks).

---

## 7. Solo-Maintainer Role & Gate Register (Single Source of Truth)

Allowed states: `MAINTAINER_OWNED`, `EXTERNAL_REQUIRED`, `UNAVAILABLE_ACCESS`, `AWAITING_APPROVAL`, `APPROVED`, `EXECUTION_AUTHORIZED`, `IN_PROGRESS`, `ACCEPTED`, `REJECTED`, `BLOCKED`.
*(Release blockers are **missing infrastructure, credentials, evidence, formal compliance approval, and independent security review** — not separate internal headcount.)*

| Role / Gate | Responsibility Model | Current Access / Assignment | Acceptance Responsibility | Required Prerequisites | Approval / Gate Status | Evidence Received | Outstanding Blockers | Final Decision |
|---|---|---|---|---|---|---|---|---|
| **OCI Administrator** (`oci-kms`) | Project Maintainer *(when authorized OCI access exists)* | `MAINTAINER_OWNED` *(access/OCIDs pending)* | `oci-kms` Vault/Key/IAM acceptance | `NEXUS_KMS_BACKEND=oci_vault`, OCIDs, HTTPS endpoints, OCI auth | `AWAITING_APPROVAL` | None | Provision OCI Vault/key & run `oci-kms` | `BLOCKED` |
| **Identity Provider Administrator** (`oidc`) | Project Maintainer *(when authorized IdP access exists)* | `MAINTAINER_OWNED` *(IdP endpoints pending)* | `oidc` issuer, JWKS, `RS256`, `tenant_id`, Redis JTI | HTTPS `NEXUS_OIDC_ISSUER` & `JWKS_URL`, `RS256`, `NEXUS_REDIS_URL` | `AWAITING_APPROVAL` | None | Configure IdP & JWKS & run `oidc` | `BLOCKED` |
| **DBA** (`postgres`, `redis`, PG/HA/DR) | Project Maintainer *(authorized DB admin)* | `MAINTAINER_OWNED` *(staging infra pending)* | `postgres` / `redis` / PG16 + `pgvector` + TLS + PgBouncer + HA + backup/restore | Isolated scratch or staging PG16 + `pgvector`, TLS `hostssl`, PgBouncer, Redis 7 | `AWAITING_APPROVAL` | None *(staging/prod)* | Provision staging DB/Redis & complete 10-item DB/DR drills | `BLOCKED` |
| **Provider Administrator** (`model-manager`, `media-providers`) | Project Maintainer *(authorized provider budgets)* | `MAINTAINER_OWNED` *(central/canary keys pending)* | `model-manager` (`__nexus_central__`) & `media-providers` canary | `NEXUS_DB_RUNTIME_URL` + `oci-kms` + bounded keys + `--allow-paid-provider-calls` | `AWAITING_APPROVAL` | None | Inject central/canary keys & authorize paid budget cap | `BLOCKED` |
| **Engineering / Product / Compliance** (`livekit` real audio & disclosure) | Project Maintainer *(internal engineering/product)* + Separate Formal Compliance Gate | `MAINTAINER_OWNED` *(internal)* / `AWAITING_APPROVAL` *(compliance)* | `livekit` (`NEXUS_ACCEPTANCE_REAL_AUDIO=1`), latency benchmarks, disclosure sign-off | Running LiveKit SFU + token server, native host audio, formal disclosure approval | `AWAITING_APPROVAL` | None *(live real audio)* | Obtain formal disclosure approval & run native-host SFU/latency checks | `BLOCKED` |
| **Independent Security Reviewer** | **External / Independent Party** *(maintainer cannot self-certify)* | `EXTERNAL_REQUIRED` (`UNASSIGNED`) | Security audit of `d1fb2c0..81c9f7e` (Groups B–E) + uncommitted workspace (Group F) | Independent reviewer + access to `INDEPENDENT_REVIEW_REQUEST.md` | `AWAITING_APPROVAL` | None *(Groups B–F)* | External reviewer assignment, audit & disposition | `BLOCKED` |

---

## 8. Concise Operational Runbooks & External Submission Guides

**Maintainer-Executed Checks (when authorized infrastructure & credentials are available):**
1. **`oci-kms`:** Configure `NEXUS_KMS_BACKEND=oci_vault`, OCIDs, crypto/mgmt HTTPS endpoints, and IAM policies; run `python -m src.core.external_acceptance --group oci-kms --json`; archive redacted JSON + `OCIVaultKMSProvider` / `OCIVaultSecretProvider` health & wrap/unwrap logs.
2. **`oidc`:** Configure HTTPS OIDC issuer & JWKS (`RS256` only, `tenant_id` claim) + Redis JTI store; run `python -m src.core.external_acceptance --group oidc --json`; archive redacted JSON + positive/negative token & JTI revocation evidence.
3. **`postgres` / `redis`:** Distinguish scratch (`127.0.0.1:5433` / `16379` w/ scratch markers & destructive opt-ins) vs. staging/prod (PG16 + `pgvector`, `hostssl`, `sslmode=require`/`verify-full`, PgBouncer, `nexus_admin`/`nexus_app`/`nexus_maintenance`, HA failover, encrypted backup/restore drill); archive signed 10-item checklist + redacted harness JSON.
4. **`model-manager` / `media-providers`:** Provision encrypted `__nexus_central__` OpenRouter row + bounded Deepgram/Cartesia/ElevenLabs/OpenAI canary keys with explicit `--allow-paid-provider-calls` budget cap; archive redacted JSON + settlement/budget logs.
5. **`livekit` (`NEXUS_ACCEPTANCE_REAL_AUDIO=1`):** With formal compliance approval in place, run `NEXUS_ACCEPTANCE_LIVE_SFU=1 NEXUS_ACCEPTANCE_REAL_AUDIO=1 python -m src.core.external_acceptance --group livekit --json` on native host; archive peak `> 0` audio roundtrip, `30 ms` / `120 ms` barge-in latency metrics, and disclosure/consent verification.

**Genuinely External / Independent Submissions:**
6. **Independent Security Reviewer (`INDEPENDENT_REVIEW_REQUEST.md`):** Audit `d1fb2c0..81c9f7e` (Groups B–E) and current uncommitted workspace changes (Group F); return written findings, severity/remediation recommendations, accepted risks (if any), and final disposition.

---

## 9. Evidence Submission Record Template

Every submitted acceptance record must include (with zero plaintext secrets):
`Acceptance Group` | `Executor / Reviewer` | `Target Environment` (`scratch` / `staging`) | `Approval Reference` | `Harness Command / Procedure` | `Execution Date (UTC)` | `Result` (`PASS` / `FAIL` / `BLOCKED` / `NOT_RUN`) | `Evidence Location` | `Relevant Logs / Reports` | `Secret-Redaction Confirmation` | `Known Failures & Limitations` | `Disposition`.

---

## 10. Twelve-Step Staging Acceptance Sequence

1. Confirm maintainer access/credentials for target external services and record required formal approvals.
2. Establish isolated staging environment (zero shared/prod DBs).
3. Validate `oci-kms` (`exit_code=0`).
4. Validate `oidc` and `redis` (`exit_code=0`).
5. Validate `postgres` and application persistence / RLS / `pgvector`.
6. Validate `model-manager` prerequisites (`NEXUS_DB_RUNTIME_URL` + `oci-kms` + `__nexus_central__`).
7. Execute approved non-paid integration acceptance (`exit_code=0`).
8. Complete independent security review (`INDEPENDENT_REVIEW_REQUEST.md` Groups B–F) and resolve findings.
9. Obtain formal recording-disclosure compliance approval for real-audio testing.
10. Execute approved `NEXUS_ACCEPTANCE_REAL_AUDIO=1` LiveKit real-audio and `30 ms` / `120 ms` latency acceptance.
11. Execute separately authorized paid provider canaries (`media-providers --allow-paid-provider-calls`).
12. Collect and archive final redacted staging acceptance evidence records.

---

## 11. Production Promotion Controls (Separate from Staging)

Production promotion remains **`BLOCKED`** until all 10 gates are satisfied:
1. Successful staging acceptance across all non-paid and authorized canary groups.
2. DBA HA failover and encrypted backup/restore drill sign-off.
3. Independent security reviewer disposition (`APPROVED` with zero unclosed Critical/High findings).
4. OIDC (`RS256` HTTPS) and OCI Vault KMS production approval.
5. Provider canary and budget-cap approval.
6. Live `NEXUS_ACCEPTANCE_REAL_AUDIO=1` and native-host latency benchmark evidence.
7. Recording-disclosure compliance sign-off (Product/Compliance + Engineering Lead).
8. Operational monitoring & alerting readiness (`/api/health`, `/metrics`, dashboards).
9. Rollback & recovery runbook approval.
10. Explicit production release authorization.
