# Nexus Release Candidate Readiness, Evidence Index & Migration Plan

**Date:** 2026-12-08  
**Branch / Base Commit:** `main` @ `81c9f7e` (+ uncommitted Phase 1 Voice Runtime Consolidation & Consent-Gate changes)  
**Scope:** Local engineering verification, legacy migration plan, PostgreSQL fixture root-cause analysis, and release readiness checklist.

---

## 1. Release Candidate Evidence Index

| Domain | Primary Implementation | Primary Test / Report Evidence | Status | Notes |
|---|---|---|---|---|
| **Architecture & Component Inventory** | `poc/voice-agent/src/{core,speech,telephony,web,tools,harness2}/` | [PROJECT_HISTORY_AND_INTEGRATIONS.md](file:///Users/karthikeya.s/Documents/agent/docs/PROJECT_HISTORY_AND_INTEGRATIONS.md), [overview.md](file:///Users/karthikeya.s/Documents/agent/docs/architecture/overview.md) | **PASS** | Canonical runtime consolidated under `src/core/`, `src/speech/`, `src/telephony/`. |
| **Voice Runtime Consolidation** | `src/core/{transport,qualification_guardrails,openrouter_accounting}.py`, `src/voice_engine/__init__.py` | `poc/voice-agent/tests/test_voice_engine_import_boundary.py` (`4 passed`) | **PASS** | AST + subprocess (`-W error::DeprecationWarning`) + shim parity verified. |
| **Consent & Recording Disclosure** | `src/core/{session,livekit_agent,livekit_worker}.py` | `poc/voice-agent/tests/test_worker_interrupt_handler.py` (`16 passed`), `tests/test_telecom_compliance.py` | **PASS** | Pre-disclosure inbound audio gated; recording consent independent of disclosure. |
| **Voice, Speech & Telephony** | `src/speech/{factory,deepgram_stt,cartesia_tts,elevenlabs_tts}.py`, `src/telephony/` | `test_livekit_browser_voice.py`, `test_phase2a_*`, `test_phase2b_telephony.py`, `test_speech_providers.py`, `test_twilio_*`, `test_exotel_*` (`78 passed` w/ voice runtime suite) | **PASS** | Offline/mocked transport verified; live SFU audio `NOT_RUN`. |
| **Text-Agent & Multi-Agent** | `src/core/{text_agent,conversational_execution,multi_agent}.py` | `tests/test_stage3c1_text_agent_e2e.py`, `tests/test_stage3h2_conversational_execution.py`, `tests/test_multi_agent_integration.py` | **PASS** | Offline execution & recovery verified; PG-backed tests require DB. |
| **MCP, n8n, Agent-Reach & Mem0** | `src/tools/{mcp_bridge,n8n_bridge,agent_reach_adapter}.py`, `src/core/mem0_adapter.py` | `test_mcp_tools.py`, `test_n8n_integration.py`, `test_agent_reach_integration.py`, `test_mem0_integration.py`, `test_stage3d14_*` | **PASS** | Offline/mocked adapters verified; live external servers/pgvector `BLOCKED`/`NOT_RUN`. |
| **ModelManager & AI Media Engine** | `src/core/{model_manager,model_adapters,media_adapters,media_providers,media_worker,media_workspace}.py` | `test_phase_b2_model_manager_hardening.py`, `test_stage3g1..5*.py`, `test_platform_ui_and_media.py` | **PASS** | Offline/mocked verified; live paid calls `BLOCKED` (`--allow-paid-provider-calls`). |
| **Security & Tenant Isolation** | `src/core/{auth,kms,db_config,redis_guard,egress_gate,security}.py` | 19 security suites (`160 passed, 1 skipped, 2 deselected, 2 PG errors`) | **PASS** *(offline)* | 2 PG fixture errors in `tests/test_p04_telephony_webhooks_and_sessions.py` (see Section 3). |
| **Gated Acceptance Harness** | `src/core/external_acceptance.py` | `poc/voice-agent/tests/test_stage3k_external_acceptance.py` (`16 passed`) | **PASS** | All 7 external groups report `BLOCKED` (`exit_code=2`) when infra absent. |
| **Python 3.12 Compatibility** | `pyproject.toml` (`>=3.11`), `cpython-3.12.14` | AST + `compile()` check across 273 `.py` files (`0 errors`) | **PASS** *(static)* / **NOT_RUN** *(pytest)* | `python3.12` binary lacks `pytest`/deps (no installs permitted). |
| **Offline Regression Suite** | `poc/voice-agent/tests` (`-m "not integration" --ignore=tests/test_live_sfu_integration.py`) | Full offline run | **PASS** | **`327 passed, 34 skipped, 0 failed`**. |
| **Live External Acceptance** | `postgres`, `redis`, `oci-kms`, `oidc`, `model-manager`, `livekit`, `media-providers` | `python -m src.core.external_acceptance --prerequisites-only --json` | **BLOCKED / NOT_RUN** | Requires external owner provisioning & explicit approvals. |

---

## 2. Legacy Compatibility Migration Plan (`src/voice_engine/`)

### Current State
- **17 legacy modules preserved in `poc/voice-agent/src/voice_engine/`:**
  `audio_streaming.py`, `benchmark_runner.py`, `cartesia_adapter.py`, `clause_chunker.py`, `contracts.py` (non-`TransportMode` parts), `deepgram_adapter.py`, `elevenlabs_adapter.py`, `interfaces.py`, `livekit_bridge.py`, `livekit_worker_integration.py`, `metrics_exporter.py`, `observability.py`, `pcm_framing.py`, `postgres_persistence.py`, `provider_adapters.py`, `session_manager.py`, `voice_model_qualification.py`, `voicestudio_adapter.py` (plus compatibility shims `openrouter_accounting.py`, `qualification_guardrails.py`, and lazy `__init__.py`).
- **Production imports:** **0** across `src/{core,speech,telephony,web,tools,harness2}/` (enforced by `test_voice_engine_import_boundary.py`).
- **Consumer Inventory:**
  - **`poc/voice-agent/tests/` (2 files):** `test_phase_b2_model_manager_hardening.py` (shim consumer), `test_voice_engine_import_boundary.py` (boundary test).
  - **Root `tests/` — Group A (Shim-only consumers, 9 files):** `test_phase3c4b_step1_guardrails.py`, `test_phase3c4b_step2a_openrouter_astra_pro.py`, `test_phase3c4c_openrouter_reasoning_accounting.py`, `test_phase3c4d_step2j_oss_and_cartesia_remediation.py`, `test_step2d_adapter_and_reconciliation_audit.py`, `test_step2e_durable_openrouter_accounting.py`, `test_step2f_durable_accounting_integration.py`, `test_step2g_e2e_voice_cost_audit.py`, `test_voice_cost_enforcement.py`.
  - **Root `tests/` — Group B (Legacy module consumers, 12 files):** `test_phase3c1_voice_engine.py`, `test_phase3c2_postgres_persistence.py`, `test_phase3c2_voice_engine_adapters.py`, `test_phase3c3_livekit_worker_e2e.py`, `test_phase3c4a_local_sfu_qualification.py`, `test_phase3c4b_step2a_readiness.py`, `test_phase3c4d_step1_voice_qualification.py`, `test_phase3c4d_step2a_streaming_worker.py`, `test_phase3c4d_step2b_readiness.py`, `test_phase3c4d_step2e_live_worker_guardrails.py`, `test_phase3c4d_step2i_budget_enforcement.py`, `test_phase3c4e_barge_in_race.py`.

### Migration Order & Verification
1. **Step 1 (Update Shim Consumers):** Update `poc/voice-agent/tests/test_phase_b2_model_manager_hardening.py` and the 9 Group A root tests to import from `src.core.{transport,openrouter_accounting,qualification_guardrails}`. *Verify:* run those 10 test files + `test_voice_engine_import_boundary.py`.
2. **Step 2 (Deprecate & Archive Group B + Legacy Modules — Requires Owner Approval):** Obtain explicit owner approval to archive the 17 legacy modules and the 12 Group B Phase 3C tests together (or migrate any retained assertions to `src.core`/`src.speech`). *Verify:* full `poc/voice-agent` offline suite (`327 passed`) + root non-integration suite.
3. **Step 3 (Final Shim Removal):** After deprecation window closes, remove `src/voice_engine/` compatibility shims and update `test_voice_engine_import_boundary.py`.
- **Risks:** Deleting legacy modules before Step 2 breaks root `pytest` collection on the 12 Group B files; removing shims before Step 1 breaks the 10 Group A / B2 files.

---

## 3. PostgreSQL-Dependent Test Investigation (`tests/test_p04_telephony_webhooks_and_sessions.py`)

- **Observed Errors:**
  - `test_exotel_and_twilio_outbound_http_dispatch_and_durable_opt_out` (`ERROR` at setup)
  - `test_voice_session_model_manager_routing_and_consent_revocation` (`ERROR` at setup)
- **Root Cause (Unavailable Infrastructure + Missing Marker, NOT an App Defect):**
  1. Both tests use the `isolated_telephony_pg` fixture ([test_p04_telephony_webhooks_and_sessions.py:53-75](file:///Users/karthikeya.s/Documents/agent/tests/test_p04_telephony_webhooks_and_sessions.py#L53-L75)), which calls `apply_schema_migrations(mig_url)` when `NEXUS_DB_MIGRATION_URL` and `NEXUS_DB_RUNTIME_URL` are set.
  2. [tests/conftest.py:57-58](file:///Users/karthikeya.s/Documents/agent/tests/conftest.py#L57-L58) calls `os.environ.setdefault(...)` for both URLs pointing to `host=127.0.0.1 port=5433 dbname=nexus_telephony`, bypassing the fixture's `if not mig_url or not run_url: pytest.skip(...)` guard.
  3. Neither test is decorated with `@pytest.mark.integration`, so `-m "not integration"` still selects them, and `psycopg.connect` fails with `ConnectionRefusedError` on `127.0.0.1:5433` because no PostgreSQL server is running.
- **Exact Prerequisites Required:** A running isolated PostgreSQL 16 test instance on `127.0.0.1:5433` with `nexus_admin` / `nexus_app` roles and `nexus_telephony` database (or explicit `@pytest.mark.integration` tagging in a future test-hygiene PR).

---

## 4. Release Readiness Checklist

| Area | Status | Evidence / Blocker |
|---|---|---|
| **Architecture Stability** | **COMPLETE (Local)** | Phase 1 consolidation complete; `327 passed, 34 skipped`; AST/subprocess boundary tests passing. |
| **API & UI Verification** | **COMPLETE (Offline)** | `test_platform_ui_and_media.py`, `test_stage3f5_frontend.py`, `test_stage3f6_e2e_journeys.py`, `test_stage3h5_control_plane_ui.py`, `test_p01_http_ingress_and_oidc.py` passing (`12 passed` offline; 2 PG-dependent API tests require DB). |
| **Authentication & Authorization** | **COMPLETE (Local)** / **BLOCKED (Live OIDC)** | `test_phase_b_oidc_and_config_hardening.py`, `test_p01_*` pass offline; live OIDC JWKS/issuer `BLOCKED`. |
| **Tenant Isolation** | **COMPLETE (Local)** / **BLOCKED (Prod PG)** | 21-table RLS policies + `SessionRegistry` tested; staging/prod PG DBA sign-off `BLOCKED`. |
| **Secret Management** | **COMPLETE (Local)** / **BLOCKED (OCI KMS)** | Gitleaks 8.30.1 clean; `redact_secret_text` active; OCI Vault KMS acceptance `BLOCKED`. |
| **Consent & Privacy** | **COMPLETE (Local)** / **BLOCKED (Compliance)** | Pre-disclosure audio gate + independent recording consent verified (`16 passed`); compliance sign-off `BLOCKED`. |
| **Provider Cost Controls** | **COMPLETE (Local)** / **BLOCKED (Live Canary)** | OpenRouter/Cartesia/Deepgram budget & settlement tests pass; live paid canaries `BLOCKED`. |
| **Durable Execution & Recovery** | **COMPLETE (Offline)** | Text-agent, `ConversationalExecutionEngine`, `maintenance_runner` offline tests pass. |
| **Observability & Audit Logging** | **COMPLETE (Local)** | `scrub_sensitive_string`, `VoiceEvent` audit, `GLOBAL_METRICS` verified offline. |
| **Backup & Disaster Recovery** | **BLOCKED (Staging/Prod)** | Local scratch PG16 backup/restore verified earlier; staging/prod encrypted OCI backup & HA drill `BLOCKED` (DBA). |
| **Operational Monitoring** | **PENDING (Infra)** | Prometheus metrics endpoints implemented; staging alerting/dashboards pending deployment. |
| **Security Review** | **BLOCKED** | Independent external review of `d1fb2c0..81c9f7e` + current uncommitted workspace changes (`INDEPENDENT_REVIEW_REQUEST.md`) pending (cannot be self-certified by Project Maintainer). |
| **Infrastructure Acceptance** | **BLOCKED** | All 7 groups in `external_acceptance.py` `BLOCKED` on missing external infrastructure, credentials, or explicit authorizations. |
| **Python 3.12 Runtime Re-Verify** | **NOT_RUN** | Static AST/compile clean (`273/273`); `pytest` on 3.12 `NOT_RUN` (no 3.12 packages installed). |
| **Rollback Planning** | **COMPLETE** | Phase 1 shims + lazy `voice_engine/__init__.py` preserve drop-in rollback; release manifests recorded. |

---

## 5. Release Inventory (Frozen RC Scope)

- **Repository & Revision:** `main` @ `81c9f7e` (53 commits) + uncommitted Phase 1 Voice Runtime Consolidation, Consent-Gate fixes, Harness 2, and RC documentation.
- **Python & Dependencies:** `requires-python >= 3.11` (`pyproject.toml`, classifiers `3.11`–`3.14`); runtime verified on Python `3.14.6` (`.venv`); static AST/compile verified on Python `3.12.14` (`273/273` files, 0 errors; `pytest` on 3.12 `NOT_RUN` due to no 3.12 packages). Core deps: `fastapi`, `uvicorn`, `psycopg[binary]`, `psycopg-pool`, `redis`, `oci`, `PyJWT`, `cryptography`, `pydantic`, `httpx`, `aiohttp`, `livekit*`, `mem0ai==2.2.1`, `feedparser==6.0.14`, `yt-dlp==2026.8.19`.
- **Application Entry Points (`poc/voice-agent/src/`):**
  - Control Plane & Metrics: `src/web/server.py` (`/api/health`, `/api/v1/memory/health`, `/metrics`)
  - LiveKit Voice Worker: `src/core/livekit_worker.py`
  - Isolated Media Worker: `src/core/media_worker.py`
  - Automated Maintenance Runner: `src/core/maintenance_runner.py`
  - Gated Acceptance Harness: `src/core/external_acceptance.py`
  - Config Recovery & Role Provisioning CLIs: `src/core/config_recovery.py`, `src/core/role_provisioning.py`
  - Harness 2 CLI: `src/harness2/cli.py` / `src/harness2/__main__.py`
- **Configuration References (Non-Secret):** Validated in `src/core/config_schema.py` (`NEXUS_ENV`, `NEXUS_KMS_BACKEND`, `NEXUS_OCI_*`, `NEXUS_OIDC_*`, `NEXUS_DB_{RUNTIME,MAINTENANCE}_URL`, `NEXUS_REDIS_URL`, `NEXUS_STT_PROVIDER`, `NEXUS_TTS_PROVIDER`, `NEXUS_MODEL_EXECUTION_MODE`, `NEXUS_OPENROUTER_MAX_*`, `NEXUS_CARTESIA_*`, `NEXUS_DEEPGRAM_*`, `NEXUS_STREAM_TOKEN_SECRET`, `NEXUS_METRICS_AUTH_TOKEN`, `LIVEKIT_*`, `DEEPGRAM_API_KEY`, `CARTESIA_API_KEY`, `ELEVENLABS_API_KEY`). Templates: `.env.example`, `.env.production.example`, `infra/terraform/terraform.tfvars.example`.
- **External & Persistence Dependencies:** PostgreSQL 16 (+ `pgvector` for Mem0), Redis 7 (JTI revocation + lease fencing), LiveKit SFU, OCI Vault KMS, OIDC IdP (`RS256`), OpenRouter, Deepgram, Cartesia, ElevenLabs, Twilio/Exotel, n8n, MCP servers.
- **Infrastructure-as-Code Templates:** `infra/terraform/{oci_control_plane,hetzner_media_plane,network_firewalls,backups_and_secrets}.tf`, `wireguard_mesh.conf.tpl`.

---

## 6. Deployment, Configuration & Operational Handoff Audit

- **Verified Controls:**
  - `src/core/config_schema.py` enforces `strict_mode` (`staging`/`production`) TLS (`sslmode=require|verify-ca|verify-full` for Postgres, `rediss://` for Redis, `https://` for OIDC issuer/JWKS), `RS256`-only JWT/OIDC, no `mock` STT/TTS in worker, and explicit `NEXUS_METRICS_AUTH_TOKEN` / `NEXUS_STREAM_TOKEN_SECRET`.
  - Secret hygiene: Gitleaks 8.30.1 clean in git history; `redact_secret_text` and `scrub_sensitive_string` scrub DSNs/tokens in logs and acceptance outputs.
  - Incident response & rollback: Phase 1 `src/voice_engine/` shims preserve drop-in compatibility; `PHASE_3B_2_9_RELEASE_MANIFEST.sha256` and `PHASE_3B_2_9_1_RELEASE_MANIFEST.sha256` anchor earlier milestones.
- **Identified Gaps / Ambiguities (Non-Code, Infra/Ops):**
  - `pgvector` extension & managed HA failover + encrypted OCI Object Storage backup/restore drill are defined in `infra/terraform/` and `EXTERNAL_ACCEPTANCE_OWNERS.md`, but **not yet provisioned or executed** in staging/prod.
  - Under the solo-maintainer model in [EXTERNAL_ACCEPTANCE_OWNERS.md](file:///Users/karthikeya.s/Documents/agent/docs/EXTERNAL_ACCEPTANCE_OWNERS.md), the Project Maintainer may execute the operational checks once infrastructure/credentials exist, while independent security review and formal recording-disclosure compliance approval remain separate `BLOCKED` gates.
