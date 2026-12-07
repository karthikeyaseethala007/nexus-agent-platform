# Nexus Autonomous Progress Ledger

**Last Updated:** 2026-12-07
**Git HEAD:** `b43de1a`+ (`main`) — Phase B (`c5e6151`) reviewed `APPROVED` (`c519d03f`); Phase C (`b08f801`, `13f5b62`, `b43de1a`) and Phase C.2 commits are `SELF-VERIFIED` and awaiting independent review.
**Overall Verdict:** **`LOCALLY VERIFIED (PY3.14 & PY3.12, SELF-VERIFIED) — EXTERNAL ACCEPTANCE PENDING`**
**Current Task:** Phase C.2 Part A (`redis_guard` hardening + `--redis-mode readonly|scratch`) complete (`281 passed, 7 skipped`); Parts B & C (`D1=NO`, `D2=NO`) remain `BLOCKED` on image download authorization.

---

## 1. Verified Offline Baselines (Separated by Scope)
- **Nexus Platform-Only Offline Baseline (`.venv`, Python `3.14.6`, 2026-12-07):**
  - Command: `cd poc/voice-agent && .venv/bin/python -m pytest --ignore-glob='*postgres*' --ignore=tests/test_live_sfu_integration.py --ignore=tests/test_harness2.py -q`
  - Result: **`281 passed, 7 skipped in 14.79s`** (`exit_code=0`)
- **Python 3.12 Clean-Clone Offline Baseline (`venv312`, Python `3.12.14`, 2026-12-07):**
  - Command: `pytest --ignore-glob='*postgres*' --ignore=tests/test_live_sfu_integration.py --ignore=tests/test_harness2.py -q` (temp clone of `c5e6151`, deleted after run)
  - Result: **`275 passed, 7 skipped in 15.08s`** + **`66 passed in 13.21s`** (guard, Stage 3K, Phase B)
- **Redis Guard & Stage 3K Acceptance Harness (2026-12-07):**
  - Command: `cd poc/voice-agent && .venv/bin/python -m pytest tests/test_redis_isolation_guard.py tests/test_stage3k_external_acceptance.py -q`
  - Result: **`21 passed in 0.33s`** (`exit_code=0`)
- **Static & Secret Verification:**
  - `node --check poc/voice-agent/src/web/static/*.js`: **`JS_SYNTAX_OK`**
  - `tomllib.load('poc/voice-agent/pyproject.toml')`: **`TOML_OK`**
  - `gitleaks detect --no-git --source=poc/voice-agent/src --redact`: **`no leaks found`** (`~8.99 MB`)
- **External Acceptance Prerequisites (`--prerequisites-only`):**
  - Command: `.venv/bin/python -m src.core.external_acceptance --prerequisites-only`
  - Result: **`exit_code=2` (`BLOCKED: 7, PASS: 0, FAIL: 0, NOT_RUN: 0`)**
- **Harness 2 (Separate Developer Tool — NOT part of Nexus Platform Baseline):**
  - Kept untracked in `poc/voice-agent/src/harness2/` and `poc/voice-agent/tests/test_harness2.py` (`10 passed` when run independently; excluded from Nexus totals).

---

## 2. Persistent Task Ledger

| Task ID | Requirement | Objective | Dependencies | Owner | Files | Status | Tests | Review | Evidence | Blockers | Next action |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `T-AUDIT-01` | `GEMINI.md` / Directive §3 | Verify `HEAD`, baseline `237 passed, 7 skipped`, `TODO`/`NotImplementedError` scan | None | Lead + `research` subagent | `poc/voice-agent/src/**`, `docs/REMAINING_WORK.md` | `PASS` | `237 passed, 7 skipped in 15.11s`; `22 passed in 0.13s`; `JS_SYNTAX_OK`; `TOML_OK`; `gitleaks` `CLEAN` | `research` subagent (`a1f390ed`): 0 `TODO`/`FIXME` in `src/` | Verified 2026-12-05 | None | None |
| `T-RULES-01` | `GEMINI.md` | Enforce local-only, no-push, no-unapproved-install/DB rules over all skills | None | Lead + `self` subagent | `GEMINI.md`, `.gitignore` | `PASS` | Subagent (`67d7561b`) confirmed `<user_rules>` loaded | `gitleaks --redact`: `no leaks found` | Commits `acda995`, `c07accd` | None | None |
| `T-CLEANUP-01` | Cleanup Part 1 | Prepare archive plan & PoC doc review without moving/deleting files | `T-AUDIT-01` | Lead | `docs/ARCHIVE_PLAN.md` | `PASS` | `gitleaks --redact`: `no leaks found` | Self-verified against `docs/evidence/` (`315` files) | `docs/ARCHIVE_PLAN.md` | Awaiting user confirmation of destination & backup | Execute archive move only after approval |
| `T-DOCS-RECONCILE` | Acceptance & Handoff Sync | Reconcile `REMAINING_WORK.md` (`3+11+2+10+1=27` + `3` deferred), `POSTGRES_SECURITY_REVIEW_PACKAGE.md` (`PGSYSCONFDIR`, diff scope), and `PYTHON_312_VERIFICATION_PLAN.md` (`237+7` / `24`) | `T-PG-SEC-01` | Lead | `docs/REMAINING_WORK.md`, `docs/POSTGRES_SECURITY_REVIEW_PACKAGE.md`, `docs/PYTHON_312_VERIFICATION_PLAN.md`, `docs/FINAL_ACCEPTANCE_REPORT.md` | `PASS` | `JS_SYNTAX_OK`; `TOML_OK`; `gitleaks --redact`: `no leaks found` | Verified all paths & commands against repo | Verified 2026-12-05 | None | Ready for independent security review & commit approval |
| `T-PG-SEC-01` | `REQ-PG-DESTRUCTIVE-GUARD` / `ADR-021/022` | Harden & package Postgres destructive-test safeguard for independent review | `T-AUDIT-01` | Lead + `research` subagent (`63f18b99`, `ff09e875`) | `src/core/db_config.py`, `src/core/external_acceptance.py`, `tests/test_phase2c_postgres.py`, `tests/test_phase2d_persistence_stress.py`, `tests/test_postgres_isolation_guard.py`, `docs/POSTGRES_SECURITY_REVIEW_PACKAGE.md` | `PASS` (Offline; Independent Review Required) | `24 passed in 0.14s` (`test_postgres_isolation_guard.py` + `test_stage3k_external_acceptance.py`) | Subagent `63f18b99` found `test_phase2d` skip-on-error, `test_phase2c` unredacted skip, and `parse_db_target` edge cases; all fixed & re-reviewed by `ff09e875` | `docs/POSTGRES_SECURITY_REVIEW_PACKAGE.md` | External independent security reviewer sign-off required before any live DB test | Obtain independent security review |
| `T-PY312-01` | `REQ-DEC-007` | Verify fresh install & offline baseline on Python 3.12 | `P1=YES` authorization | Lead | `requirements.txt`, `poc/voice-agent/pyproject.toml`, `docs/PYTHON_312_VERIFICATION_PLAN.md` | `PASS (Clean Clone, SELF-VERIFIED)` | `66 passed in 13.21s` + `275 passed, 7 skipped in 15.08s` (`c5e6151`, `Python 3.12.14`) | Self-verified; temp dir deleted | `docs/STAGE_3L_READINESS.md` | None | None |
| `T-EXT-PG` | `REQ-ADR-002/009/019` | Live PostgreSQL 16 + RLS acceptance (ephemeral local scratch container) | `apply_schema_migrations` (`nexus_admin`) + `NEXUS_ALLOW_DESTRUCTIVE_TEST_DB=1` | Same-agent DBA (local scratch) | `src/core/db_config.py`, `src/core/model_persistence.py`, `src/telephony/persistence.py`, `tests/conftest.py`, `tests/test_phase2c_fault_injection.py`, `tests/test_postgres_isolation_guard.py` | `PASS (LOCAL SCRATCH, SELF-VERIFIED, SAME-AGENT DBA)` | `--group postgres`: `exit_code=0` (`PASS: 1`); 6-file run: `34 passed`; `test_phase2c_fault_injection.py`: `7 passed` on PG16 scratch (`4` `backend=postgres`, `3` non-DB; SQLite offline); guard+3K: `28 passed` | History: `d5ddb1ae` & `3032aa73` `APPROVED WITH CONDITIONS`; `d6df0af0` `NOT APPROVED` on `2e16412`/`688171d`; `d1fb2c0`, `382c8ca`, `366c973`, & `maint_url` update **unreviewed independently** | `validate_test_db_url_if_destructive` + fixture/marker guards | Live prod/shared DB `BLOCKED`; `d1fb2c0`+ unreviewed | Independent review of `d1fb2c0`..HEAD & external owner handoffs |
| `T-EXT-REDIS` | `REQ-ADR-013` | Live Redis 7 JTI revocation acceptance | Redis instance | DBA | `src/core/auth.py` | `BLOCKED` | `NOT_RUN` (`exit_code=2`) | N/A | `docs/ACCEPTANCE_HANDOFF_CHECKLISTS.md` | Missing `NEXUS_REDIS_URL` | DBA provision ephemeral Redis 7 |
| `T-EXT-KMS` | `REQ-ADR-016/020` | Live OCI Vault KMS encrypt/decrypt acceptance | OCI Vault + IAM | OCI Admin | `src/core/kms.py`, `src/core/config_recovery.py` | `BLOCKED` | `NOT_RUN` (`exit_code=2`) | N/A | `docs/ACCEPTANCE_HANDOFF_CHECKLISTS.md` | Missing `NEXUS_KMS_BACKEND=oci_vault`, OCIDs, HTTPS endpoints, OCI auth | OCI Admin supply non-secret OCIDs & IAM identity |
| `T-EXT-OIDC` | `REQ-DEC-003` | Live Keycloak OIDC `RS256` + Redis JTI acceptance | IdP + `T-EXT-REDIS` | IdP Admin | `src/core/auth.py` | `BLOCKED` | `NOT_RUN` (`exit_code=2`) | N/A | `docs/ACCEPTANCE_HANDOFF_CHECKLISTS.md` | Missing `NEXUS_OIDC_ISSUER`, `NEXUS_OIDC_JWKS_URL`, `NEXUS_REDIS_URL` | IdP Admin supply HTTPS OIDC config |
| `T-EXT-MM` | `REQ-ADR-005/018` | Live Model Manager (`__nexus_central__` + KMS) acceptance | `T-EXT-PG` + `T-EXT-KMS` | DBA + OCI Admin | `src/core/model_manager.py` | `BLOCKED` | `NOT_RUN` (`exit_code=2`) | N/A | `docs/ACCEPTANCE_HANDOFF_CHECKLISTS.md` | Missing `NEXUS_DB_RUNTIME_URL` & `oci-kms` | Complete `T-EXT-PG` & `T-EXT-KMS` |
| `T-EXT-LK` | `REQ-RM-P4-VOICE` | Live LiveKit SFU WebRTC audio roundtrip acceptance | LiveKit SFU + opt-in | App & Media Operator | `tests/test_live_sfu_integration.py` | `BLOCKED` | `NOT_RUN` (`exit_code=2`) | N/A | `docs/ACCEPTANCE_HANDOFF_CHECKLISTS.md` | Missing `LIVEKIT_*` & `NEXUS_ACCEPTANCE_LIVE_SFU=1` | Operator start local SFU & authorize |
| `T-EXT-MEDIA` | `REQ-ADR-005/015` | Live paid LLM/STT/TTS provider smoke checks | Billing opt-in + keys | App & Media Operator | `src/core/external_acceptance.py` | `BLOCKED` | `NOT_RUN` (`exit_code=2`) | N/A | `docs/ACCEPTANCE_HANDOFF_CHECKLISTS.md` | Missing `--allow-paid-provider-calls` & API keys | Obtain explicit billing authorization |
