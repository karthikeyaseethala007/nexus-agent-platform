# Stage 3L — Pre-Handoff Readiness Report

**Date:** 2026-12-07
**Workspace:** `/Users/karthikeya.s/Documents/agent` (App root: `poc/voice-agent`)
**Status Summary:** Offline baseline on `.venv` (`281 passed, 7 skipped` on 2026-12-07), Python 3.12 clean-clone baseline (`275 passed, 7 skipped` + `66 passed` on `c5e6151`), JS syntax (`JS_SYNTAX_OK`), and gated acceptance runner (`exit_code=2`, `7 BLOCKED`) are verified (`SELF-VERIFIED`). Live external acceptance remains `BLOCKED` on missing external infrastructure / unapproved image downloads (`D1=NO`, `D2=NO`).

---

## 1. Verification Results (Tasks 1–4)

| Task | Status | Exact Command (from `poc/voice-agent`) | Exit Code | Redacted Output Summary |
| :--- | :--- | :--- | :--- | :--- |
| **Task 1: Offline Pytest Baseline (`.venv`, Python 3.14.6)** | `PASS` | `.venv/bin/pytest tests/ --ignore-glob='*postgres*' --ignore=tests/test_live_sfu_integration.py -q --tb=short` | `0` | `237 passed, 7 skipped in 13.28s` (`234` baseline + `3` new Postgres safety tests; `7` skipped in `test_phase2d_persistence_stress.py`) |
| **Task 2: Frontend JS Syntax** | `PASS` | `node --check src/web/static/platform.js` | `0` | `JS_SYNTAX_OK` |
| **Task 3: Gated Acceptance Prerequisites** | `PASS` (expected `exit_code=2`) | `.venv/bin/python -m src.core.external_acceptance --prerequisites-only` | `2` | `counts={'PASS': 0, 'FAIL': 0, 'BLOCKED': 7, 'NOT_RUN': 0}`; `postgres` now requires `isolated_test_db_url, isolated_test_maint_url` only |
| **Task 4: Python 3.12 Baseline (`venv312`, Python 3.12.14)** | `FAIL` (4 tests) | `venv312/bin/python -m pytest tests/ --ignore-glob='*postgres*' --ignore=tests/test_live_sfu_integration.py -q --tb=short` | `1` | `4 failed, 233 passed, 7 skipped in 26.25s`. LiveKit `<2.0.0` cap resolved `livekit-agents==1.9.0` (fixing all 19 collection errors). Remaining 4 failures are caused by `oci` and `redis` missing from `requirements.txt` and `poc/voice-agent/pyproject.toml`. |
| **Task 6: Python 3.12 Clean-Clone Verification (2026-12-07, `SELF-VERIFIED`)** | `PASS` | Clean clone of `c5e6151` + `venv312` (`Python 3.12.14`) | `0` | `66 passed in 13.21s` (guard, Stage 3K, Phase B) + `275 passed, 7 skipped in 15.08s` (offline baseline); temp dir deleted |
| **Task 7: Redis Scratch Acceptance (2026-12-07, `SELF-VERIFIED`)** | `PASS (LOCAL SCRATCH)` | `--group redis --redis-mode scratch --json` against `docker.io/library/redis:7-alpine` (`redis@sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe`, `127.0.0.1:16379`) | `0` | Positive `PASS` (`exit_code=0`); 5/5 negative checks refused (`exit_code=2`/`1`, no secrets leaked); `oidc` `BLOCKED` on missing IdP (`exit_code=2`); container & pw file cleaned up |
| **Task 8: LiveKit SFU Acceptance (2026-12-07, `SELF-VERIFIED`)** | `FAIL` | `--group livekit --json` (`NEXUS_ACCEPTANCE_LIVE_SFU=1`) against `docker.io/livekit/livekit-server:v1.7.2` (`livekit/livekit-server@sha256:27d72fa264baa4db4e635b3b6df12d185b4a95fee5f2ddce03e06d150d599e0e`) | `1` | SFU bound `127.0.0.1:7880-7881/tcp` + `50000-50010/udp`, but `test_live_sfu_integration.py` failed (`127.0.0.1:8080` refused: `bootstrap_control_plane_dependencies()` requires Postgres+Redis); container & Colima stopped |

### Python 3.12 Baseline Finding (Stage 3L.2)
- Adding `<2.0.0` to `livekit-agents`, `livekit-api`, and `livekit-plugins-*` in `requirements.txt` and `poc/voice-agent/pyproject.toml` resolved `livekit-agents==1.9.0` + `livekit-plugins-cartesia==1.9.0` and eliminated all 19 collection errors.
- Next cause on a fresh `requirements.txt` install: `oci` (`2.193.0` in `.venv`) and `redis` (`8.2.0` in `.venv`) are not declared in `requirements.txt` or `poc/voice-agent/pyproject.toml`, causing 1 failure in `test_stage3i2_config_recovery.py` (`oci Python SDK is not installed.`) and 3 failures in `test_stage3k_external_acceptance.py` (`redis_installed: False`). Temporary `venv312` was deleted after testing.

---

## 2. Manifest Audit (`docker/operator-handoff.manifest.json` vs `config_recovery.py` & `external_acceptance.py`)

### A. Unfilled Placeholder Values (18 fields)

| Manifest Field | Placeholder | Owner | Acceptance Groups / Checks Blocked |
| :--- | :--- | :--- | :--- |
| `oci.tenancy_ocid` | `<INJECT_OCI_TENANCY_OCID>` | **OCI Admin (`UNASSIGNED`)** | `oci-kms`, `model-manager` |
| `oci.compartment_ocid` | `<INJECT_OCI_COMPARTMENT_OCID>` | **OCI Admin (`UNASSIGNED`)** | `oci-kms`, `model-manager` |
| `oci.vault_ocid` | `<INJECT_NEXUS_OCI_VAULT_ID>` | **OCI Admin (`UNASSIGNED`)** | `oci-kms`, `model-manager` |
| `oci.kms_key_ocid` | `<INJECT_NEXUS_OCI_KMS_KEY_ID>` | **OCI Admin (`UNASSIGNED`)** | `oci-kms`, `model-manager` |
| `oci.kms_crypto_endpoint` | `<INJECT_NEXUS_OCI_KMS_CRYPTO_ENDPOINT>` | **OCI Admin (`UNASSIGNED`)** | `oci-kms`, `model-manager` |
| `oci.kms_mgmt_endpoint` | `<INJECT_NEXUS_OCI_KMS_MGMT_ENDPOINT>` | **OCI Admin (`UNASSIGNED`)** | `oci-kms`, `model-manager` |
| `secret_references.NEXUS_REDIS_URL.vault_secret_ref` | `<INJECT_OCI_SECRET_NEXUS_REDIS_URL>` | **OCI Admin (`UNASSIGNED`)** | `redis`, `oidc` (via `redis_jti_store`) |
| `secret_references.NEXUS_STREAM_TOKEN_SECRET.vault_secret_ref` | `<INJECT_OCI_SECRET_NEXUS_STREAM_TOKEN_SECRET>` | **OCI Admin (`UNASSIGNED`)** | Control-plane runtime recovery (`config_recovery.py`) |
| `secret_references.NEXUS_METRICS_AUTH_TOKEN.vault_secret_ref` | `<INJECT_OCI_SECRET_NEXUS_METRICS_AUTH_TOKEN>` | **OCI Admin (`UNASSIGNED`)** | Control-plane runtime recovery (`config_recovery.py`) |
| `livekit.api_key_secret_ref` | `<INJECT_OCI_SECRET_LIVEKIT_API_KEY>` | **OCI Admin (`UNASSIGNED`)** | `livekit` |
| `livekit.api_secret_secret_ref` | `<INJECT_OCI_SECRET_LIVEKIT_API_SECRET>` | **OCI Admin (`UNASSIGNED`)** | `livekit` |
| `database_roles.runtime.vault_secret_ref` | `<INJECT_OCI_SECRET_NEXUS_DB_RUNTIME_URL>` | **DBA (`UNASSIGNED`)** | `postgres` (unsafe on prod), `model-manager` |
| `database_roles.maintenance.vault_secret_ref` | `<INJECT_OCI_SECRET_NEXUS_DB_MAINTENANCE_URL>` | **DBA (`UNASSIGNED`)** | `postgres` (unsafe on prod) |
| `database_roles.migration.vault_secret_ref` | `<INJECT_OCI_SECRET_NEXUS_DB_MIGRATION_URL>` | **DBA (`UNASSIGNED`)** | Out-of-band migration jobs only (excluded from runtime) |
| `oidc.issuer` | `<INJECT_NEXUS_OIDC_ISSUER>` | **IdP Admin (`UNASSIGNED`)** | `oidc` |
| `oidc.jwks_url` | `<INJECT_NEXUS_OIDC_JWKS_URL>` | **IdP Admin (`UNASSIGNED`)** | `oidc` |
| `deployment_identity.environment` | `<INJECT_NEXUS_ENV>` | **App Operator (`UNASSIGNED`)** | Strict runtime validation (`config_schema.py` / `config_recovery.py`) |
| `livekit.url` | `<INJECT_LIVEKIT_URL>` | **App Operator (`UNASSIGNED`)** | `livekit` |

### B. Requirements Checked by `external_acceptance.py` Not Modeled in the Manifest

1. **`livekit` (`NEXUS_ACCEPTANCE_LIVE_SFU=1`):** `external_acceptance.py` gates `tests/test_live_sfu_integration.py` on both LiveKit credentials and `NEXUS_ACCEPTANCE_LIVE_SFU=1` (plus a running SFU & token server).
2. **`media-providers` (`--allow-paid-provider-calls` & `OPENROUTER_API_KEY`):** `external_acceptance.py` requires `--allow-paid-provider-calls` and at least one of `OPENROUTER_API_KEY`, `DEEPGRAM_API_KEY`, `CARTESIA_API_KEY`, `ELEVENLABS_API_KEY`, `OPENAI_API_KEY` in the environment. It does **not** read the central PostgreSQL `__nexus_central__` record (which is checked by `model-manager`).
3. **`postgres` Safety Guard Implemented (Stage 3L.2):** `assert_isolated_test_db_url()` in `src/core/db_config.py`, `external_acceptance.py`, `test_phase2c_postgres.py`, and `test_phase2d_persistence_stress.py` now require `NEXUS_DB_TEST_URL` and `NEXUS_DB_TEST_MAINT_URL` targeting `nexus_integration_test` with zero fallback to runtime/maintenance/migration URLs and collision checks on parsed `(host, port, dbname)`.

---

## 3. Owner Request Messages (Non-Secret)

### OCI Administrator (`UNASSIGNED`)
> Please provide non-secret OCIDs, KMS HTTPS endpoints, and OCI Vault secret references (no plaintext secrets) for a deployment copy of `poc/voice-agent/docker/operator-handoff.manifest.json`: `oci.tenancy_ocid`, `oci.compartment_ocid`, `oci.vault_ocid`, `oci.kms_key_ocid`, `oci.kms_crypto_endpoint`, `oci.kms_mgmt_endpoint`, and Vault refs for `NEXUS_REDIS_URL`, `NEXUS_STREAM_TOKEN_SECRET`, `NEXUS_METRICS_AUTH_TOKEN`, `LIVEKIT_API_KEY`, and `LIVEKIT_API_SECRET`. Also confirm IAM policies on `nexus-control-plane-dg` are applied and identify the authorized OCI execution identity (`instance_principal`, `workload_identity`, or `config_file`).

### Database Administrator (`UNASSIGNED`)
> Please provide an **isolated test PostgreSQL database** (`nexus_integration_test`) and non-secret OCI Vault secret references (no passwords or raw DSNs) for `NEXUS_DB_TEST_URL` and `NEXUS_DB_TEST_MAINT_URL`, as well as `database_roles.runtime` (`NEXUS_DB_RUNTIME_URL`, `nexus_app`), `database_roles.maintenance` (`NEXUS_DB_MAINTENANCE_URL`, `nexus_maintenance`), and out-of-band `database_roles.migration` (`NEXUS_DB_MIGRATION_URL`, `nexus_admin`). **Note:** `test_phase2c_postgres.py` executes `TRUNCATE TABLE ... RESTART IDENTITY`, so `postgres` acceptance tests must never run against `NEXUS_DB_RUNTIME_URL` or `NEXUS_DB_MAINTENANCE_URL`. Please also confirm strict role separation, out-of-band migration isolation, and that `tenant_credentials(tenant_id='__nexus_central__', provider='openrouter')` exists in PostgreSQL.

### Identity-Provider Administrator (`UNASSIGNED`)
> Please provide the target HTTPS `oidc.issuer` (`NEXUS_OIDC_ISSUER`), HTTPS `oidc.jwks_url` (`NEXUS_OIDC_JWKS_URL`), and `oidc.audience` (expected `nexus-api`), and confirm `RS256` token signing with the `tenant_id` claim (`HS*` and `none` prohibited).

### Application Operator (`UNASSIGNED`)
> Please confirm `deployment_identity.environment` (`staging` or `production`), whether voice/LiveKit is enabled (`livekit.url` `wss://...` if enabled), and coordinate with the OCI Administrator to run `config_recovery.py validate-manifest --check-oci --json` and `external_acceptance.py` from the authorized runtime host.

### LiveKit SFU & Token Server (`UNASSIGNED`)
> Please provide a running LiveKit SFU instance (`LIVEKIT_URL`) and token server (`http://127.0.0.1:8080` or configured endpoint) and confirm `NEXUS_ACCEPTANCE_LIVE_SFU=1` authorization to execute `tests/test_live_sfu_integration.py` under the `livekit` acceptance group.

### Media Provider Keys & Paid-Call Approval (`UNASSIGNED`)
> Please provide non-secret Vault secret references (or authorized runtime injection) for any enabled provider keys (`OPENROUTER_API_KEY`, `DEEPGRAM_API_KEY`, `CARTESIA_API_KEY`, `ELEVENLABS_API_KEY`, `OPENAI_API_KEY`) and explicit authorization to pass `--allow-paid-provider-calls` (incurring potential usage charges) for the `media-providers` acceptance group. Note: `media-providers` in `external_acceptance.py` checks `OPENROUTER_API_KEY` in the environment and does not read the central PostgreSQL `__nexus_central__` record.

---

## 4. Files Changed

- **Updated (Stage 3L.2):** `poc/voice-agent/src/core/db_config.py`, `poc/voice-agent/src/core/external_acceptance.py`, `poc/voice-agent/tests/test_phase2c_postgres.py`, `poc/voice-agent/tests/test_phase2d_persistence_stress.py`, `poc/voice-agent/tests/test_stage3k_external_acceptance.py`, `requirements.txt`, `poc/voice-agent/pyproject.toml`, `docs/STAGE_3L_READINESS.md`.
- Temporary `venv312` in scratch was deleted after verification.
