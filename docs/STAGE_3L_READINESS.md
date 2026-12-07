# Stage 3L — Pre-Handoff Readiness Report

**Date:** 2026-12-07
**Workspace:** `/Users/karthikeya.s/Documents/agent` (App root: `poc/voice-agent`)
**Status Summary:** Offline baseline on `.venv` (`288 passed, 7 skipped in 15.07s` on 2026-12-07, including `7` new DataChannel interrupt handler tests in `test_worker_interrupt_handler.py`), Python 3.12 clean-clone baseline (`275 passed, 7 skipped` + `66 passed` on `c5e6151`), guard + Stage 3K suites (`36 passed in 0.46s`), JS syntax (`JS_SYNTAX_OK`), and gated acceptance runner (`exit_code=2`, `7 BLOCKED`) are verified (`SELF-VERIFIED`). Local PG16 scratch and Redis scratch acceptance passed (`SELF-VERIFIED`). In Phase C.11 (`SELF-VERIFIED`, `mock STT/TTS, local_dev KMS, non-strict http JWKS`), `test_live_sfu_integration.py` was split (`1c2dca0`) into 5 mock-mode checks (which passed in `--group livekit --json`: `5 passed, 2 skipped in 5.37s`, `exit_code=0`; note `external_acceptance.py` counts skipped tests as `PASS`) and 2 `NEXUS_ACCEPTANCE_REAL_AUDIO=1` audible-audio tests (`NOT_RUN` / skipped in mock mode). **Correction to C.7:** the frames observed in C.7 were WebRTC silence keepalive frames (`peak == 0`), so C.7 roundtrip "audio" evidence did NOT show audible audio. Audible audio, `interrupt-to-silence` time, and the `30 ms` / `120 ms` requirements remain `NOT_RUN` pending a real or tone TTS and a native-host benchmark. Production/external acceptance remains `BLOCKED`.

---

## 1. Verification Results (Tasks 1–4)

| Task | Status | Exact Command (from `poc/voice-agent`) | Exit Code | Redacted Output Summary |
| :--- | :--- | :--- | :--- | :--- |
| **Task 1: Offline Pytest Baseline (`.venv`, Python 3.14.6)** | `PASS` | `.venv/bin/pytest tests/ --ignore-glob='*postgres*' --ignore=tests/test_live_sfu_integration.py -q --tb=short` | `0` | `237 passed, 7 skipped in 13.28s` (`234` baseline + `3` new Postgres safety tests; `7` skipped in `test_phase2d_persistence_stress.py`) |
| **Task 2: Frontend JS Syntax** | `PASS` | `node --check src/web/static/platform.js` | `0` | `JS_SYNTAX_OK` |
| **Task 3: Gated Acceptance Prerequisites** | `PASS` (expected `exit_code=2`) | `.venv/bin/python -m src.core.external_acceptance --prerequisites-only` | `2` | `counts={'PASS': 0, 'FAIL': 0, 'BLOCKED': 7, 'NOT_RUN': 0}`; `postgres` now requires `isolated_test_db_url, isolated_test_maint_url` only |
| **Task 4: Python 3.12 Baseline (`venv312`, Python 3.12.14)** | `FAIL` (4 tests; **Resolved in Task 6**) | `venv312/bin/python -m pytest tests/ --ignore-glob='*postgres*' --ignore=tests/test_live_sfu_integration.py -q --tb=short` | `1` | `4 failed, 233 passed, 7 skipped in 26.25s`. LiveKit `<2.0.0` cap resolved `livekit-agents==1.9.0`; remaining 4 failures were missing `oci`/`redis` (resolved in `requirements.txt` & `pyproject.toml`, verified in Task 6). |
| **Task 5: Local PG16 Scratch Acceptance (2026-12-06, `SELF-VERIFIED`)** | `PASS (LOCAL SCRATCH)` | `.venv/bin/python -m src.core.external_acceptance --group postgres`, 6 `*postgres*` files, `test_phase2c_fault_injection.py` | `0` | `--group postgres` `PASS: 1`; 6-file run `34 passed` (`0 skipped`); `test_phase2c_fault_injection.py` `7 passed` (`4` on `backend=postgres`, `3` non-DB; SQLite offline); `30 passed` PG guard+3K (`36 passed` w/ Redis guard); container/Colima stopped. |
| **Task 6: Python 3.12 Clean-Clone Verification (2026-12-07, `SELF-VERIFIED`)** | `PASS` | Clean clone of `c5e6151` + `venv312` (`Python 3.12.14`) | `0` | `66 passed in 13.21s` (guard, Stage 3K, Phase B) + `275 passed, 7 skipped in 15.08s` (offline baseline); temp dir deleted |
| **Task 7: Redis Scratch Acceptance (2026-12-07, `SELF-VERIFIED`)** | `PASS (LOCAL SCRATCH)` | `--group redis --redis-mode scratch --json` against `docker.io/library/redis:7-alpine` (`redis@sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe`, `127.0.0.1:16379`) | `0` | Positive `PASS` (`exit_code=0`); 5/5 negative checks refused (`exit_code=2`/`1`, no secrets leaked); `oidc` `BLOCKED` on missing IdP (`exit_code=2`); container & pw file cleaned up |
| **Task 8: LiveKit Full-Stack Scratch Acceptance (Phase C.4, 2026-12-07, `SELF-VERIFIED`)** | `FAIL` | `--group livekit --json` (`NEXUS_ACCEPTANCE_LIVE_SFU=1`) with scratch PG16 + Redis + `livekit/livekit-server:v1.7.2` (`sha256:27d72fa264baa4db4e635b3b6df12d185b4a95fee5f2ddce03e06d150d599e0e`) + `src.web.server` + `src.core.livekit_worker` | `1` | PG `SELECT 1`, Redis `PING`, SFU `200`, control plane `8080` (`404` on `/health`), and worker started; all 3 tests in `test_live_sfu_integration.py` failed with `401` on `GET /api/token` (test sends static `DEV_AUTH_TOKEN`, server requires signed JWT). Containers & Colima stopped. |
| **Task 9: LiveKit Full-Stack Scratch w/ RS256 OIDC Auth (Phase C.5, 2026-12-07, `SELF-VERIFIED`)** | `FAIL` | `--group livekit --json` (`NEXUS_ACCEPTANCE_LIVE_SFU=1`, `NEXUS_ACCEPTANCE_AUTH_TOKEN` RS256 JWT + loopback JWKS; `mock STT/TTS, local_dev KMS`) | `1` | PG `SELECT 1`, Redis `PING`, SFU `200`, JWKS `200`, control plane `8080` (`401` unauth), and worker started; RS256 OIDC auth passed (`401` resolved), and all 3 tests in `test_live_sfu_integration.py` failed with `403 ERR_ROOM_TENANT_FORBIDDEN` (`3 failed in 0.13s`) because legacy test room names lack `_tenant_room_prefix(tenant_id)` (`nexus-voice-<tenant_id>-`). Does not cover real providers, real OCI KMS, or the production stack. Containers & Colima stopped. |
| **Task 10: LiveKit Full-Stack Scratch w/ Tenant Rooms & JTI Check (Phase C.6, 2026-12-07, `SELF-VERIFIED`)** | `FAIL` | `--group livekit --json` (`NEXUS_ACCEPTANCE_LIVE_SFU=1`, `NEXUS_ACCEPTANCE_AUTH_TOKEN`, `mock STT/TTS, local_dev KMS, non-strict http JWKS`) | `1` | JTI revocation `POST /api/v1/admin/tokens/revoke` `200` -> revoked token `401` (Redis `cmdstat_exists:calls=7`, `cmdstat_setex:calls=1`); `test_live_sfu_integration.py`: `3 passed, 1 failed in 16.85s` (roundtrip, two-session isolation, and `403 ERR_ROOM_TENANT_FORBIDDEN` passed; `test_live_sfu_end_to_end_interruption_and_barge_in` failed `remote_participants == {}` because worker uses explicit agent dispatch). `http` JWKS worked only with `NEXUS_ENV` unset; strict HTTPS, real providers, real OCI KMS, and prod stack NOT verified. Containers & Colima stopped. |
| **Task 11: LiveKit Full-Stack Scratch w/ Session Dispatch & Tightened Roundtrip (Phase C.7, 2026-12-07, `SELF-VERIFIED`)** | `FAIL` | `--group livekit --json` (`NEXUS_ACCEPTANCE_LIVE_SFU=1`, `NEXUS_ACCEPTANCE_AUTH_TOKEN`, `NEXUS_TENANT_ID=tenant-c7`, `mock STT/TTS, local_dev KMS, non-strict http JWKS`) | `1` | Dispatched via `POST /api/v1/agents` + `POST /api/v1/sessions` + `GET /api/token?session_id=...`: `3 passed, 1 failed in 2.57s` (roundtrip, two-session isolation, and `403 ERR_ROOM_TENANT_FORBIDDEN` passed; **C.11 correction:** roundtrip frames were WebRTC silence keepalive frames `peak == 0`, NOT audible audio; `test_live_sfu_end_to_end_interruption_and_barge_in` failed on `publish_latency_ms < 50.0` at `208.42 ms` on Colima VM). Containers & Colima stopped. |
| **Task 12: LiveKit DataChannel 30-Run Latency Diagnostic (Phase C.8, 2026-12-07, `SELF-VERIFIED`, `DIAGNOSTIC`)** | `DIAGNOSTIC` (not acceptance) | Temp script outside repo reusing `fetch_dispatched_session_token` (`30` `publish_data` calls in one session; `mock STT/TTS, local_dev KMS, non-strict http JWKS`) | `0` | Run 1 (cold SCTP): `207.0242 ms`; Runs 2–30 (`n=29`): `min=0.2410 ms`, `median=0.3372 ms`, `p95=0.5629 ms`, `max=0.6771 ms` (all 30: `median=0.3381 ms`, `p95=0.6055 ms`); skipping latency check left `0` post-latency assertions and clean disconnect; committed test unchanged (`FAIL` remains until latency criterion decision). Containers & Colima stopped. |
| **Task 13: DataChannel Interrupt Handler + Live Barge-In & Negative Controls (Phase C.10, 2026-12-07, `SELF-VERIFIED`)** | `FAIL` (Live) / `PASS` (Offline) | `test_worker_interrupt_handler.py` (`7 passed`), offline baseline (`288 passed, 7 skipped`), `--group livekit --json` (`NEXUS_ACCEPTANCE_LIVE_SFU=1`, `mock STT/TTS, local_dev KMS, non-strict http JWKS`), + 2 negative controls | `1` (Live) / `0` (Offline) | Offline: `7 passed in 1.43s`; baseline `288 passed, 7 skipped in 16.10s`. Live run 1 (`ca35f61`): worker returned `barge_in` ack and both negative controls passed (`neg1` no-interrupt timed out, `neg2` non-caller ignored), but WebRTC `AudioStream` kept ticking 10ms silence frames (`52 -> 92`). Live run 2 (`9928edf`, requiring non-silent `peak > 0` frames): `2 failed, 2 passed in 17.34s` because `MockSTT`/`MockTTS` in `livekit_worker` emit `0` non-silent audio frames (`peak == 0`). `30 ms` / `120 ms` latency requirements `NOT_RUN` pending native-host benchmark. Containers & Colima stopped. |
| **Task 14: Split Live SFU Tests (Mock-Mode vs `NEXUS_ACCEPTANCE_REAL_AUDIO=1`) (Phase C.11, 2026-12-07, `SELF-VERIFIED`)** | `PASS` (Mock-Mode) / `NOT_RUN` (Audible Audio) | `--group livekit --json` (`NEXUS_ACCEPTANCE_LIVE_SFU=1`, `mock STT/TTS, local_dev KMS, non-strict http JWKS`) + negative control (`neg1`) | `0` | `--group livekit --json`: `5 passed, 2 skipped in 5.37s` (`external_acceptance.py` counts skipped tests as `PASS`); back-to-back `pytest -rs -s -q`: `1 failed, 4 passed, 2 skipped` (`cold_first_publish_ms=205.0375`, `interrupt_to_ack_ms=210.0425`, `steady_median_ms=0.2021`); `neg1` passed. Audible audio (`peak > 0`), `interrupt-to-silence` time, and `30 ms` / `120 ms` requirements are `NOT_RUN` pending real/tone TTS and native-host benchmark. Containers & Colima stopped. |

### Python 3.12 Baseline Finding (Stage 3L.2 — Resolved)
- Adding `<2.0.0` to `livekit-agents`, `livekit-api`, and `livekit-plugins-*` plus declaring `oci>=2.193.0,<3.0.0` and `redis>=8.2.0,<9.0.0` in `requirements.txt` and `poc/voice-agent/pyproject.toml` resolved all failures; clean-clone verification on Python `3.12.14` (`c5e6151`, `Task 6`, `SELF-VERIFIED`) passed `66 passed` (guard/Stage 3K/Phase B) and `275 passed, 7 skipped` (offline baseline), with temp dir deleted.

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
- **Added/Updated (Phase C.3–C.10):** `poc/voice-agent/src/core/redis_guard.py`, `poc/voice-agent/src/core/livekit_worker.py`, `poc/voice-agent/tests/test_redis_isolation_guard.py`, `poc/voice-agent/tests/test_worker_interrupt_handler.py`, `poc/voice-agent/tests/test_live_sfu_integration.py`, `docs/EXTERNAL_ACCEPTANCE_OWNERS.md`, `docs/DEMO_CHECKLIST.md`, `docs/SPEC_KIT_INSTALL.md`, `docs/INDEPENDENT_REVIEW_REQUEST.md`, `docs/STAGE_3L_READINESS.md`, `docs/FINAL_ACCEPTANCE_REPORT.md`, `docs/REMAINING_WORK.md`, `docs/AUTONOMOUS_PROGRESS.md`.
- Temporary `venv312` and all ephemeral containers/logs were removed after verification.
