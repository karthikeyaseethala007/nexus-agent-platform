# Project Context Capsule — Nexus Agent Platform

**Purpose:** Compact handoff context for a fresh ChatGPT session.  
**Last Verified:** 2026-12-05 (`LOCALLY COMPLETE — EXTERNAL ACCEPTANCE PENDING`)  
**Workspace:** `/Users/karthikeya.s/Documents/agent` (`poc/voice-agent`)

## 1. Current State Summary
- **Codebase State:** Offline Release Candidate stabilized. Control plane (`src/web/server.py`, FastAPI/Uvicorn), Agent Registry (`250+` library), Model Manager (OpenRouter primary, `CENTRAL` + `TENANT`), Mem0 (`2.2.1`), Agent-Reach (`1.6.1`), MCP/n8n bridges, Media Engine (FFmpeg worker), LiveKit voice runtime, Config Recovery (`config_recovery.py`), and Gated External Acceptance Harness (`external_acceptance.py`) are all implemented.
- **Offline Test Baseline:** `237 passed, 7 skipped in 11.02s` (`0 failed`) via:
  `cd poc/voice-agent && .venv/bin/pytest tests/ --ignore-glob='*postgres*' --ignore=tests/test_live_sfu_integration.py --ignore=tests/test_harness2.py -q --tb=short`
- **Postgres Guard & Stage 3K:** `24 passed in 0.14s` (`tests/test_postgres_isolation_guard.py` + `tests/test_stage3k_external_acceptance.py`).
- **JS Syntax:** `node --check poc/voice-agent/src/web/static/platform.js` -> `JS_SYNTAX_OK`.
- **External Acceptance Harness:** `.venv/bin/python -m src.core.external_acceptance --prerequisites-only` -> `exit_code=2` (`BLOCKED: 7, PASS: 0, FAIL: 0, NOT_RUN: 0`).

## 2. Key Architectural Decisions
- **Orchestration:** n8n Community Edition via external webhooks only (Apache 2.0 `LICENSE` kept distinct from n8n Sustainable Use License; `ADR-000`, `ADR-001`).
- **Control Plane / Auth / KMS:** FastAPI + Uvicorn (`DEC-001`), Keycloak OIDC `RS256` with `tenant_id` claim + fail-closed Redis JTI revocation (`DEC-003`), OCI Vault KMS (`DEC-002`, `nexcred:v2` + audited `v1` dual-read `DEC-004`).
- **Database Role Separation:** `NEXUS_DB_RUNTIME_URL` (`nexus_app`), `NEXUS_DB_MAINTENANCE_URL` (`nexus_maintenance`), `NEXUS_DB_MIGRATION_URL` (`nexus_admin`, strictly out-of-band only).
- **LLM Gateway:** OpenRouter primary (`DEC-008`, `DEC-009`); central key stored KMS-encrypted in PostgreSQL `tenant_credentials(tenant_id='__nexus_central__', provider='openrouter')`.

## 3. Hard Constraints (Must Preserve)
- Work locally; **no GitHub push** and **no GitHub repo required**.
- **No** infrastructure provisioning, Terraform apply, service/container startup, DB creation, or schema migrations without explicit authorization.
- **No** replacement secrets, credential rotation, or plaintext secrets in logs/reports/manifests.
- **No** automatic paid provider calls (`--allow-paid-provider-calls` required in `external_acceptance.py`).
- Preserve existing architecture and the `237 passed, 7 skipped` offline baseline.

## 4. Current Blockers & Next Step
- **Blocker:** Local macOS environment has no `~/.oci/config`, `oci` CLI, `.env`, `terraform.tfstate`, PostgreSQL, Redis, OIDC IdP, or LiveKit SFU; Stage 3I.7/3I.8 admin contacts are unidentified.
- **Next Recommended Task:** Complete Stage 3I.6–3I.8 external operator handoff (populate a deployment copy of `poc/voice-agent/docker/operator-handoff.manifest.json`, validate with `config_recovery.py validate-manifest --check-oci`, and run `external_acceptance.py` on authorized infrastructure).
