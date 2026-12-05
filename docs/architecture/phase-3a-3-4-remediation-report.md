# Nexus Agent Platform: Phase 3A.3.4 Remediation Report

**Phase:** 3A.3.4 — Credential Removal, Principal-Bound Approvals, Async Cancellation Safety & Reproducible Evidence  
**Date:** 2026-11-25  
**Scope:** Local isolated development, hardening, database verification, and source-and-test packaging only  
**Gate 3B Staging Status:** **NOT APPROVED** (do not self-authorize; awaiting independent review)  

---

## 1. Executive Summary

Phase 3A.3.4 remediates every finding identified in the Phase 3A.3.3 source audit while preserving the existing Nexus Model Manager and Voice Agent architecture:

1. **Zero Hardcoded Runtime Credentials:** Removed all `DEFAULT_LOCAL_*` database URLs, embedded development passwords, `DEFAULT_DEV_AUTH_TOKEN`, and LiveKit secret fallbacks from runtime modules. Database configuration helpers fail closed when environment variables are absent, malformed, or contain placeholders.
2. **Credential-Free Migrations & Out-of-Band Role Provisioning:** Removed all literal `PASSWORD '...'` clauses from schema migration SQL (`schema_migrations.py`) and created an external credential provisioning, rotation, and revocation utility (`role_provisioning.py`).
3. **Principal-Bound Human Approvals:** Replaced caller-supplied `approver_id` / `requested_by` string trust with cryptographic JWT principal verification (`src/core/auth.py`), enforcing verified identity, tenant scoping, RBAC permissions, and unconditional separation of duties—and failing closed when no authentication boundary is configured.
4. **Safe Asynchronous Cancellation & Attempt Fencing:** Added explicit `asyncio.CancelledError` handling across `ModelManager.execute_tool_call()`, `MCPToolBridge`, and `N8NWorkflowBridge`, distinguishing pre-dispatch cancellation (`CANCELLED`) from post-dispatch ambiguity (`UNKNOWN` + `reconciliation_required = TRUE`), with per-attempt `execution_nonce` fencing preventing late executor threads from overwriting `UNKNOWN`, reconciled, or superseded states.
5. **Complete Reproducible Evidence Bundle:** Packaged all root Model Manager source/tests, complete Voice Agent source/tests, migration/provisioning modules, configuration templates, verification logs, and a complete SHA-256 manifest.

---

## 2. Finding-by-Finding Remediation Evidence

### 2.1 Removal of Hardcoded Database & Runtime Credentials
- **Changes Made:**
  - [`poc/voice-agent/src/core/db_config.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/db_config.py): Deleted `DEFAULT_LOCAL_RUNTIME_URL`, `DEFAULT_LOCAL_MIGRATION_URL`, `DEFAULT_LOCAL_MAINTENANCE_URL`, and the `allow_test_default` parameter. Implemented `_validate_conninfo()` to reject empty strings, placeholder tokens (`replace_with_`, `<inject_`, `changeme`), and malformed DSNs while redacting credentials via `redact_db_url()` and `redact_exception_message()`.
  - [`poc/voice-agent/src/core/model_persistence.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_persistence.py) & [`poc/voice-agent/src/telephony/persistence.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/telephony/persistence.py): Added `__repr__` using redacted URIs, wrapped connection and identity failures with credential redaction, and blocked `init_schema=True` / `_init_schema()` DDL execution from runtime repositories.
  - [`poc/voice-agent/src/core/livekit_agent.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/livekit_agent.py): Removed hardcoded `"devkey"` and `"secret"` fallbacks.
  - [`poc/voice-agent/src/web/server.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/web/server.py): Removed `DEFAULT_DEV_AUTH_TOKEN`, enforced constant-time `hmac.compare_digest` against `NEXUS_DEV_AUTH_TOKEN` (failing closed if unset or `DISABLED_IN_PRODUCTION`), updated `/api/readiness` to use `NEXUS_DB_RUNTIME_URL`, and redacted database errors.
  - [`poc/voice-agent/docker/docker-compose.yml`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/docker/docker-compose.yml), [`poc/voice-agent/docker/.env.production.example`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/docker/.env.production.example), [`.env.example`](file:///Users/karthikeya.s/Documents/agent/.env.example): Replaced `nexus_admin` / `NEXUS_PG_URI` runtime references with separated `NEXUS_DB_RUNTIME_URL` (`nexus_app`), `NEXUS_DB_MIGRATION_URL`, `NEXUS_DB_MAINTENANCE_URL`, and `NEXUS_JWT_SIGNING_KEY`.
  - [`tests/conftest.py`](file:///Users/karthikeya.s/Documents/agent/tests/conftest.py) & [`poc/voice-agent/tests/conftest.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/tests/conftest.py): Isolated test-only loopback DB defaults to `pytest_configure` hooks guarded by `_assert_test_mode_allowed()`, which raises `RuntimeError` if `ENVIRONMENT`/`NEXUS_ENV` is `production`, `prod`, or `staging` or if invoked outside `pytest`. Eliminated all module-level `get_runtime_db_url()` calls from test files.
- **Verification:**
  - `test_missing_and_invalid_credentials_fail_closed`, `test_outside_pytest_and_production_mode_fail_closed`, and `test_repository_repr_and_error_redaction` in [`tests/test_database_identity_separation.py`](file:///Users/karthikeya.s/Documents/agent/tests/test_database_identity_separation.py).

### 2.2 Credential-Free Migrations & Out-of-Band Role Provisioning
- **Changes Made:**
  - [`poc/voice-agent/src/core/schema_migrations.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/schema_migrations.py): Removed all `PASSWORD '...'` literals from `MIGRATION_DDL_SQL`. Roles `nexus_app` and `nexus_maintenance` are created/enforced as `NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS`, schema `CREATE` is revoked on `public`, and table/sequence grants are explicitly reset and scoped to minimum required DML.
  - [`poc/voice-agent/src/core/role_provisioning.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/role_provisioning.py): Added out-of-band role credential management (`provision_role_password`, `provision_all_from_env`, `revoke_role_credentials`) using `psycopg.sql` identifier/literal quoting and enforcing `>= 16` character non-placeholder secrets.
- **Credential Lifecycle Procedure (Outside Migrations):**
  1. **Creation:** Run offline `apply_schema_migrations()` as `nexus_admin` to create schema objects, RLS policies, and passwordless role definitions. Inject initial credentials from secret manager (e.g. GCP Secret Manager / AWS Secrets Manager / Vault) via `NEXUS_PROVISION_APP_PASSWORD` and `NEXUS_PROVISION_MAINT_PASSWORD`, executing `python -m src.core.role_provisioning`.
  2. **Rotation:** Generate new CSPRNG credentials in secret manager; invoke `provision_role_password(migration_url, role, new_password)` during dual-secret rollover window, update `NEXUS_DB_RUNTIME_URL` / `NEXUS_DB_MAINTENANCE_URL` in secret-injected workload pods, and roll pods cleanly.
  3. **Revocation:** On suspected compromise, invoke `revoke_role_credentials(migration_url, role)` which executes `ALTER ROLE <role> WITH NOLOGIN PASSWORD NULL`, immediately blocking password logins and terminating credential reuse.
  4. **Recovery:** Re-provision fresh high-entropy credentials via `provision_role_password()`, re-enable `LOGIN`, verify `verify_runtime_identity()` / `verify_maintenance_identity()`, and audit `nexus_maintenance_audit_log` plus PostgreSQL connection logs.
- **Verification:**
  - `test_migration_ddl_contains_no_static_passwords`, `test_nexus_app_ddl_role_creation_and_audit_tampering_blocked`, `test_maintenance_role_minimum_privilege_boundaries`, and `test_disposable_db_migration_and_out_of_band_provisioning_lifecycle` verified against a disposable local PostgreSQL database (`nexus_disposable_3a34_db`).

### 2.3 Binding Approvals to Verified Authenticated Principals
- **Authentication & Authorization Boundary Trace:**
  - Tool executions enter via `ModelManager.execute_tool_call()` or directly via `PostgresModelRepository`.
  - In Phase 3A.3.3, `approve_tool_execution(..., approver_id: str)` accepted an unverified string, allowing any caller to supply arbitrary identities or spoof `requested_by`.
  - Meanwhile, the PoC HTTP server (`src/web/server.py`) only provides a shared static `NEXUS_DEV_AUTH_TOKEN` for LiveKit room tokens and does not yet integrate an enterprise OIDC/JWKS identity provider or session middleware for human approval REST endpoints.
- **Changes Made & Missing Integration Documented:**
  - Created [`poc/voice-agent/src/core/auth.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/auth.py) defining `AuthenticatedPrincipal` and strict verifier `PrincipalAuthenticator` (algorithm-pinned `PyJWT`, validating signature, `exp`, `iat`, `iss`, `aud`, `jti`, `sub`, `tenant_id`, and `permissions`). `PrincipalAuthenticator` strictly verifies tokens and never mints tokens or maintains an internal user database.
  - Updated [`PostgresModelRepository`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_persistence.py) and [`ModelManager.execute_tool_call()`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_manager.py):
    - Removed `approver_id` parameter from `approve_tool_execution()` and `reject_tool_execution()`; replaced with required `approval_token: str`.
    - Required verified `request_token` whenever `requires_human_approval=True` so `requested_by` cannot be spoofed to bypass separation of duties.
    - Required `caller_token` on `cancel_tool_execution()`, validating requester ownership or `tool:cancel`/`tool:approve` permission.
    - Unconditionally enforced `principal.principal_id != requested_by`, `principal.tenant_id == tenant_id`, and `tool:approve` permission.
    - **Fail-Closed Gap:** When `NEXUS_JWT_SIGNING_KEY` / `PrincipalAuthenticator` is not configured, all approval lifecycle methods fail closed with `AuthenticationBoundaryNotConfiguredError`. Production OIDC/SSO IdP token issuance and HTTP approval API endpoints do not exist in the PoC server yet and remain documented as mandatory prior to staging/production.
- **Verification:**
  - 13 tests in [`tests/test_tool_approval_lifecycle.py`](file:///Users/karthikeya.s/Documents/agent/tests/test_tool_approval_lifecycle.py), covering missing auth boundary fail-closed, signature inspection, unsigned (`alg=none`), forged key, expired JWT, missing permission, unverified requester rejection, self-approval (SoD), cross-tenant token rejection, TTL expiration, replay, argument tampering, concurrent approval race, and RLS isolation.

### 2.4 Safe Asynchronous Cancellation & Executor Containment
- **Inspected Execution Paths:**
  - `ModelManager.execute_tool_call()` (`asyncio.wait_for`, `loop.run_in_executor`)
  - `MCPToolBridge.execute_tool()` (`asyncio.to_thread`, background `filler_task`)
  - `N8NWorkflowBridge._execute_with_retry()` (`asyncio.wait_for`, `loop.run_in_executor`, HTTP webhook retries)
- **Changes Made:**
  - [`poc/voice-agent/src/core/model_persistence.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_persistence.py): Added `execution_nonce` column and `start_tool_execution_fenced()`, `cancel_pending_tool_execution()`, and `record_late_execution_evidence()`. Guarded `commit_tool_execution()` and `fail_tool_execution()` with `WHERE status = 'EXECUTING' AND execution_nonce = %s`. Updated `reconcile_tool_execution()` to preserve original `error_details`, record `reconciled_by`/`reconciled_at`/`reconciliation_notes`, and clear `execution_nonce = NULL`.
  - [`poc/voice-agent/src/core/model_manager.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/model_manager.py):
    - Pre-dispatch `asyncio.CancelledError` cleanly transitions `PENDING -> CANCELLED`.
    - Post-dispatch `asyncio.CancelledError` transitions `EXECUTING -> UNKNOWN` with `reconciliation_required = TRUE`, preserves `tool_execution_id` and cancellation evidence, suppresses already-committed overwrites, and re-raises `CancelledError`.
    - Attached a non-mutating `done_callback` observer to `loop.run_in_executor` futures so orphaned threads finishing after timeout/cancellation never mutate `UNKNOWN` or reconciled states and only record diagnostic notes if still `UNKNOWN` under the matching nonce.
  - [`poc/voice-agent/src/tools/mcp_bridge.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/tools/mcp_bridge.py): Propagates `asyncio.CancelledError` cleanly and awaits `filler_task` cancellation in `finally`.
  - [`poc/voice-agent/src/tools/n8n_bridge.py`](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/tools/n8n_bridge.py): Attaches deterministic `X-Idempotency-Key`, propagates `asyncio.CancelledError`, and halts blind retries on `TimeoutError` (`unknown_reconciliation_required`).
- **Verification:**
  - 11 tests in [`tests/test_tool_execution_safety.py`](file:///Users/karthikeya.s/Documents/agent/tests/test_tool_execution_safety.py), explicitly verifying cancellation before dispatch, during `run_in_executor` thread execution, after external acceptance, late executor fencing across `UNKNOWN`/reconciled/superseded attempts, cancellation during DB reconciliation, and `MCPToolBridge`/`N8NWorkflowBridge` safety.

---

## 3. Executed Verification Results (No Planned-Only Substitutions)

All tests and database checks below were **actually executed** locally on 2026-11-25 against Python 3.14.6 (`poc/voice-agent/.venv/bin/python`) and local PostgreSQL 16 (`127.0.0.1:5433`, database `nexus_telephony`) plus local LiveKit SFU (`127.0.0.1:7880`) and token server (`127.0.0.1:8080`). Zero tests were skipped, mocked for PostgreSQL integration, or merely planned.

| # | Verification Check | Exact Command | Outcome | Scope / Notes |
|---|---|---|---|---|
| 1 | Python compilation | `poc/voice-agent/.venv/bin/python -m compileall -q poc/voice-agent/src tests poc/voice-agent/tests` | **PASS (exit 0)** | All source and test files |
| 2 | Module import check | `PYTHONPATH=poc/voice-agent:. poc/voice-agent/.venv/bin/python -c "import src.core.db_config, src.core.auth, ..."` | **PASS (exit 0)** | All 14 core, telephony, speech, tool, and web modules |
| 3 | Root Model Manager & Security suite | `PYTHONPATH=poc/voice-agent:. poc/voice-agent/.venv/bin/pytest tests/ -v` | **107 passed (0 failed, 0 skipped)** | Includes live PostgreSQL 16 RLS, KMS mock custody, adapter fixtures, approvals, and async cancellation |
| 4 | Complete Voice Agent suite | `PYTHONPATH=poc/voice-agent:. poc/voice-agent/.venv/bin/pytest poc/voice-agent/tests/ -v` | **130 passed (0 failed, 0 skipped)** | Includes LiveKit SFU roundtrip, multi-process PostgreSQL locks/idempotency, codecs, compliance |
| 5 | PostgreSQL role & RLS matrix | `psql`/psycopg query on `pg_roles` & `pg_class` | **PASS** | `nexus_app` & `nexus_maintenance` have all super/create/bypass flags `False`; all 9 tenant tables have `relrowsecurity=True, relforcerowsecurity=True` |
| 6 | Secret scan (source, migrations, tests, logs, archive) | Regex scan for static passwords, keys, tokens, and URI userinfo passwords | **PASS (0 leaks)** | Verified zero embedded runtime/migration passwords across bundle and logs |
| 7 | Clean-room archive extraction & checksum check | `sha256sum` / Python `hashlib` verification against manifest | **PASS** | Verified in extracted clean directory |

**Total Automated Tests Executed & Passing:** **237 passed, 0 failed, 0 skipped** (107 root + 130 Voice Agent).

### PostgreSQL Role & RLS Verification Output
- `nexus_admin`: `rolsuper=True, rolcreaterole=True, rolcreatedb=True, rolbypassrls=True, rolcanlogin=True`
- `nexus_app`: `rolsuper=False, rolcreaterole=False, rolcreatedb=False, rolbypassrls=False, rolcanlogin=True`
- `nexus_maintenance`: `rolsuper=False, rolcreaterole=False, rolcreatedb=False, rolbypassrls=False, rolcanlogin=True`
- All 9 tenant-sensitive tables (`model_tenant_keys`, `model_tenant_credentials`, `model_tool_executions`, `model_usage_ledger`, `telephony_call_sessions`, `telephony_idempotency_records`, `telephony_recipient_locks`, `telephony_webhook_events`, `telephony_tenant_credentials`) have `relrowsecurity=True` and `relforcerowsecurity=True`.

---

## 4. Clean-Room Reproduction Instructions

To reproduce the test suites from the extracted archive in an isolated local environment:

```bash
# 1. Unzip the bundle into a clean directory
mkdir nexus-audit-verify && cd nexus-audit-verify
unzip ../nexus-phase-3a-3-4-remediation-bundle.zip

# 2. Verify every file SHA-256 checksum against manifest
python3 -c "
import hashlib
with open('../nexus-phase-3a-3-4-manifest.txt') as f:
    for line in f:
        line = line.strip()
        if not line or line.startswith('#'): continue
        expected, _, _, path = line.split(None, 3)
        actual = hashlib.sha256(open(path, 'rb').read()).hexdigest()
        assert actual == expected, f'MISMATCH: {path}'
print('ALL CHECKSUMS VERIFIED')
"

# 3. Create isolated venv and install dependencies
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt pytest pytest-asyncio anyio

# 4. Provision local PostgreSQL 16 (example on port 5433) and export credentials
export NEXUS_DB_MIGRATION_URL="postgresql://nexus_admin@127.0.0.1:5433/nexus_telephony"
export NEXUS_DB_RUNTIME_URL="postgresql://nexus_app:<SECRET>@127.0.0.1:5433/nexus_telephony"
export NEXUS_DB_MAINTENANCE_URL="postgresql://nexus_maintenance:<SECRET>@127.0.0.1:5433/nexus_telephony"

# 5. Apply credential-free migrations and out-of-band role passwords
PYTHONPATH=poc/voice-agent:. .venv/bin/python -c "
from src.core.db_config import get_migration_db_url
from src.core.schema_migrations import apply_schema_migrations
apply_schema_migrations(get_migration_db_url())
"
NEXUS_PROVISION_APP_PASSWORD="<SECRET>" NEXUS_PROVISION_MAINT_PASSWORD="<SECRET>" \
  PYTHONPATH=poc/voice-agent:. .venv/bin/python -m src.core.role_provisioning

# 6. Run both test suites
PYTHONPATH=poc/voice-agent:. .venv/bin/pytest tests/ -v
PYTHONPATH=poc/voice-agent:. .venv/bin/pytest poc/voice-agent/tests/ -v
```

> **Note:** `poc/voice-agent/tests/test_live_sfu_integration.py` (3 tests) expects a local LiveKit SFU (`ws://127.0.0.1:7880`) and token server (`http://127.0.0.1:8080`) started with matching `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`, and `NEXUS_DEV_AUTH_TOKEN`. All other 234 tests run strictly against local PostgreSQL and in-process async harnesses.

---

## 5. Known Limitations & Remaining Pre-Staging Items

1. **Production IdP / HTTP Approval Endpoint Integration:** `PrincipalAuthenticator` cryptographically verifies signed JWTs (`HS256` / pinned algorithm), and fails closed when unconfigured. Integration with an external OIDC/JWKS identity provider and authenticated HTTP REST endpoints for human approvals must be implemented before staging.
2. **External KMS Custody Validation:** Envelope encryption (`KMSProvider`) was verified with `SimulatedCloudKMS`; live GCP KMS / AWS KMS connectivity remains untested by design under Phase 3A local-only constraints.
3. **Provider Adapters (`model_adapters.py`):** OpenAI, Anthropic, Moonshot, and Alibaba adapters are validated against documented request/response/streaming/error fixtures without live paid API calls.

---

## 6. Completion Declaration

**PASS**

All required Phase 3A.3.4 remediation and verification criteria are satisfied:
- Zero hardcoded database credentials or development fallback tokens remain in runtime code or migrations.
- Out-of-band role provisioning, rotation, revocation, and least-privilege boundaries are implemented and verified against a disposable PostgreSQL instance.
- Human approvals are strictly bound to cryptographically verified principals and fail closed when unconfigured.
- Asynchronous outer task cancellation (`asyncio.CancelledError`) and late executor thread fencing are implemented and verified across all four lifecycle failure points.
- Complete, reproducible source-and-test bundle (`nexus-phase-3a-3-4-remediation-bundle.zip`) and SHA-256 manifest pass full verification and secret scanning.

**Gate 3B Staging Status:** **NOT APPROVED** (stopped for independent review).
