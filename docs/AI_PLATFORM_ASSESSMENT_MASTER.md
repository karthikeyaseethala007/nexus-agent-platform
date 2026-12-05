# AI Platform Assessment — Master Project History & Technical Reference

**Project:** Nexus Agent Platform  
**Workspace Root:** `/Users/karthikeya.s/Documents/agent` (Application root: `poc/voice-agent`)  
**Assessment Window Covered:** 2026-11-21 to 2026-12-04 (`transcript.jsonl`: 265 `USER_INPUT` turns)  
**Current State:** Offline Release Candidate Stabilized (Stage 3J.1 + Stage 3K External Acceptance Harness complete); Live Acceptance blocked on external OCI, PostgreSQL, Redis, OIDC, and LiveKit infrastructure handoff (Stage 3I.6–3I.8).

---

## 1. Original Project Vision & Objectives

**Nexus Agent Platform** is a self-hosted, multi-tenant, multi-model AI Agent Platform built around **n8n Community Edition** as its deterministic workflow orchestration spine and **LiveKit** as its real-time conversational media transport (`README.md`, `docs/architecture/overview.md`).

### Core Architectural Tenets
1. **Orchestration First, Not Rewriting:** Extend n8n via webhooks and REST APIs without forking or modifying n8n core (`ADR-001`, `ADR-000` Apache 2.0 separation from n8n's Sustainable Use License).
2. **Resource-Constrained Efficiency:** Engineered for **Ubuntu Server 24.04 LTS (ARM64)** on **Oracle Cloud Infrastructure (OCI) Ampere A1** (2 OCPU, up to 12 GB RAM, 50 GB NVMe), with Day-1 footprint discipline (`ADR-003`, `ADR-011`, `ADR-017`).
3. **Logical Model Aliases & Resilience:** Workflows bind to logical capability tiers (`tier_reasoning`, `tier_fast_chat`, `tier_embedding`) routed through a centralized AI Model Manager with OpenRouter as primary gateway (`DEC-008`, `DEC-009`).
4. **Controlled Delegation & HITL Gates:** Multi-agent delegation enforces bounded depth (`MAX_DELEGATION_DEPTH=3`), idempotency, execution fencing, and strict Human-in-the-Loop (HITL) approval gates before high-risk or production-mutating actions.
5. **Security & Isolation by Default:** Fail-closed OIDC `RS256` authentication, Redis JTI revocation, PostgreSQL Row-Level Security (RLS), strict DB role separation (`nexus_app` / `nexus_maintenance` / `nexus_admin`), and OCI Vault KMS envelope encryption.

---

## 2. Functional & Non-Functional Requirements

### Functional Requirements
- **Multi-Channel Agent Execution:** Unified control plane (`src/web/server.py`, `src/web/static/platform.html`, `platform.js`, `chat.html`, `agents.html`, `ops.html`) supporting text chat, browser voice (LiveKit WebRTC), PSTN telephony (Twilio, Exotel), n8n workflow triggers, and AG-UI event streaming.
- **Agent Registry & Library:** 250+ curated agent definitions (`src/core/agent_library.py`), tenant-scoped agent configuration (`src/core/agent_config.py`), and multi-agent delegation (`src/core/multi_agent.py`, `src/core/conversational_execution.py`).
- **Centralized AI Model Manager:** `src/core/model_manager.py`, `model_adapters.py`, `model_persistence.py`, `pricing_catalogue.py` — supporting `CENTRAL` (`__nexus_central__` encrypted DB record) and `TENANT` credential modes, `LIVE_ONLY` vs `MOCK_ALLOWED`, and token/USD spend guardrails.
- **Persistent Memory & External Reach:** Mem0 integration (`src/core/mem0_adapter.py`, `mem0ai==2.2.1`) with fallback to `AgentMemoryStore`, plus Agent-Reach external channel adapter (`src/tools/agent_reach_adapter.py`, `agent-reach==1.6.1`, `feedparser==6.0.14`, `yt-dlp==2026.8.19`, `gh 2.106.0`).
- **Media Generation Pipeline:** Isolated media worker (`src/core/media_worker.py`, `media_workspace.py`, `media_adapters.py`, `media_providers.py`, `src/tools/media_tools.py`) with FFmpeg execution and job lifecycle tracking.
- **MCP Tool Gateway:** Sandboxed MCP discovery and execution (`src/tools/mcp_bridge.py`) with tenant isolation and approval enforcement.

### Non-Functional & Security Requirements
- **Database Role Separation (`src/core/db_config.py`):**
  - `NEXUS_DB_RUNTIME_URL` -> least-privilege `nexus_app` (no superuser, `CREATEROLE`, `CREATEDB`, or `BYPASSRLS`).
  - `NEXUS_DB_MAINTENANCE_URL` -> `nexus_maintenance` for background sweeps.
  - `NEXUS_DB_MIGRATION_URL` -> `nexus_admin`, strictly out-of-band only (rejected in `control_plane`, `worker`, and `maintenance` environments).
- **Authentication & KMS (`src/core/auth.py`, `src/core/kms.py`, `src/core/config_schema.py`):**
  - Staging/production requires OIDC `RS256` (`HS*` and `none` prohibited), `tenant_id` claim, and fail-closed Redis JTI revocation (`RedisJTIRevocationStore`).
  - Staging/production requires `NEXUS_KMS_BACKEND=oci_vault` (`OCIVaultKMSProvider`); `local_dev` KMS is prohibited.
  - Legacy `OCI_VAULT_*` / `OCI_KMS_AUTH_MODE` env vars are rejected in favor of canonical `NEXUS_OCI_KMS_*`.
- **Execution Safety:** Idempotency keys, execution fencing, `UNKNOWN` state reconciliation, SSRF/subprocess protection, and comprehensive secret redaction (`redact_db_url`, `redact_secret_text`).

---

## 3. Architecture & Technology Stack

- **Control Plane:** Python 3.12 target (`.venv` running Python 3.14.6 locally), FastAPI + Uvicorn ASGI (`DEC-001`), Prometheus metrics listener on internal port `9090` (`DEC-006`).
- **Orchestration:** n8n Community Edition via external HTTP webhooks (`src/tools/n8n_bridge.py`).
- **Database & Cache:** PostgreSQL 16 + `pgvector` (authoritative relational/vector store via PgBouncer); Redis 7 (ephemeral JTI revocation and LiveKit signaling only).
- **Real-Time Voice & Media:** LiveKit SFU + Python voice worker (`src/core/livekit_agent.py`, `livekit_worker.py`, `livekit_dispatch.py`, `session.py`), Silero VAD, Deepgram STT, Cartesia/ElevenLabs TTS, Twilio/Exotel adapters (`src/telephony/`), and FFmpeg media pipeline.
- **Cloud / IaC Definitions:** `infra/terraform/` (`oci_control_plane.tf`, `backups_and_secrets.tf`, `hetzner_media_plane.tf`, `network_firewalls.tf`, `wireguard_mesh.conf.tpl`, `terraform.tfvars.example`) — declarative templates only; not applied.

---

## 4. Chronological Milestone & Decision History

| Date | Stage / Phase | Key Outcomes & Rationale |
| :--- | :--- | :--- |
| **2026-11-21** | **Phase 1 & 2A** | Initialized repo, governance docs, ADRs (`ADR-000`–`ADR-008`), STRIDE threat model, isolated Voice Agent PoC, security remediation, and Phase 2A LiveKit WebRTC runtime. |
| **2026-11-22** | **Phase 2B–2D & 3A.3** | Added Twilio/Exotel telephony adapters, fault injection, multi-process persistence stress tests (`test_phase2d_persistence_stress.py`), Model Manager provider selection (OpenRouter primary), and Phase 3A.3 hardening. |
| **2026-11-24 – 25** | **Phase 3A.3.4, 3B.1, 3B.2.1–3B.2.3** | Formalized `DEC-001`–`DEC-009` in `phase-3b-1-1-decision-log.md`; migrated to FastAPI/Uvicorn ASGI, `OCIVaultKMSProvider`, `config_schema.py`, `db_config.py`, and `auth.py`. |
| **2026-11-26 – 27** | **Phase 3B.2.4–3B.2.9.1 & 3C.1–3C.4A** | Closed lease-loss/fencing gaps, bootstrap validation, release manifests, and began Phase 3C real-time voice engine & local LiveKit SFU qualification. |
| **2026-11-28** | **Phase 3C.4B–3C.4E & Steps 2A–2Q** | Implemented zero-cost provider qualification guardrails (`qualification_guardrails.py`, `openrouter_accounting.py`), open-source readiness (`LICENSE` Apache 2.0 confirmed, Gitleaks secret scan, CycloneDX SBOM, `SECURITY.md` cleanup). |
| **2026-11-29 – 12-02** | **Stage 3D & 3E.1-R.1** | Integrated secure MCP/n8n execution, text-agent runtime (`text_agent.py`), and controlled pilot startup checks. |
| **2026-12-02 – 03** | **Stage 3F.1–3F.6** | Integrated 250+ agent library, multi-agent delegation, durable execution, and Platform UI (`platform.html`, `platform.js`, `server.py`). |
| **2026-12-03** | **Stage 3G.1–3G.5** | Built AI Media Generation Engine, isolated media worker, FFmpeg pipeline, and media provider adapters. |
| **2026-12-03 – 04** | **Stage 3H.1–3H.10** | Unified agent-to-media & conversational execution, verified PG16 scratch (`20 passed in 2.66s`, cleaned up), integrated Agent-Reach (`1.6.1`) & Mem0 (`2.2.1`), stabilized yt-dlp/GitHub/Web channels (`18 passed in 2.49s`). |
| **2026-12-04** | **Stage 3I.1–3I.8** | Confirmed local workspace has no populated `.env` or OCI identity; built `config_recovery.py`, `operator-handoff.manifest.json`, multidimensional readiness/owner checklist (`30 passed in 0.16s`), and prepared Stage 3I.7/3I.8 external handoff messages & tracker (blocked on missing admin contacts/channel). |
| **2026-12-04** | **Stage 3J & 3J.1** | Stabilized offline release candidate: fixed `session.py` user-turn history recording before `MODEL_MANAGER_UNCONFIGURED`, fixed `test_concurrent_livekit_sessions_isolation`, and fixed `test_e7` in `test_phase2d_persistence_stress.py` to reuse `pg_repo` skip fixture. |
| **2026-12-04** | **Stage 3K** | Implemented `external_acceptance.py` gated runner across 7 infrastructure groups with `--prerequisites-only`, `--dry-run`, `--allow-paid-provider-calls`, secret redaction, and exit codes `0`/`1`/`2`/`3` (`10 passed in 0.15s`; full offline baseline `234 passed, 7 skipped in 14.17s`). |

---

## 5. Problems Encountered & Resolutions

1. **Missing Local Secrets / Unreachable OCI Vault (Stage 3I.1–3I.8):** Local macOS workstation has no `~/.oci/config`, `oci` CLI, `.env`, or `terraform.tfstate`. Resolved without generating replacement secrets by building `config_recovery.py` + `operator-handoff.manifest.json` with strict `VALID`/`MISSING`/`INACCESSIBLE`/`BLOCKED` multidimensional reporting and owner-specific handoff requests.
2. **Voice Session History Dropped on `MODEL_MANAGER_UNCONFIGURED` (Stage 3J):** `_process_user_turn_inner` in `src/core/session.py` returned early before `_append_history`, causing `test_livekit_voice_agent_unconfigured_model_manager_fails_closed` to fail. Fixed by recording the redacted user turn before the `model_manager is None` guard.
3. **Concurrent LiveKit Test Missing `ModelManager` (Stage 3J):** `test_concurrent_livekit_sessions_isolation` in `test_phase2a_livekit_runtime.py` lacked a `ModelManager` after scripted PoC replies were removed. Fixed by injecting a `ModelManager` with `httpx.MockTransport`.
4. **Unconditional Postgres Connection in `test_e7` (Stage 3J.1):** `test_e7_connection_pool_exhaustion_and_graceful_recovery` in `test_phase2d_persistence_stress.py` omitted the `pg_repo` fixture and failed with `Connection refused` when Postgres was offline. Fixed by adding `pg_repo: PostgresTelephonyRepository` to its signature.

---

## 6. Verification Evidence & Current Baseline

- **Offline Pytest Baseline (Stage 3K final run):**
  - `cd poc/voice-agent && .venv/bin/pytest tests/ --ignore-glob='*postgres*' --ignore=tests/test_live_sfu_integration.py -q --tb=short`
  - **Result:** `234 passed, 7 skipped in 14.17s` (`0 failed`; the 7 skips are `test_phase2d_persistence_stress.py` skipping cleanly because `127.0.0.1:5433` is offline).
- **External Acceptance Harness (Stage 3K):**
  - `.venv/bin/pytest tests/test_stage3k_external_acceptance.py -v` -> `10 passed in 0.15s`
  - `.venv/bin/python -m src.core.external_acceptance --prerequisites-only` -> `exit_code=2`, `BLOCKED: 7, PASS: 0, FAIL: 0, NOT_RUN: 0`
  - `.venv/bin/python -m src.core.external_acceptance --group invalid-group --json` -> `exit_code=3`
- **Frontend JS Syntax:** `node --check poc/voice-agent/src/web/static/platform.js` -> `JS_SYNTAX_OK`
- **Stage 3I Config Recovery Tests:** `.venv/bin/pytest tests/test_stage3i2_config_recovery.py tests/test_stage3i4_operator_handoff.py tests/test_stage3i5_handoff_hardening.py -v` -> `30 passed in 0.16s`

---

## 7. Explicit Constraints & Boundaries (Preserved)

- Work locally; **do not** push to GitHub or create/require a GitHub repository.
- Preserve existing architecture; do not introduce unnecessary dependencies.
- Do not provision OCI/cloud infrastructure, run `terraform apply`/`destroy`, or start external services.
- Do not create databases, execute migrations, or modify schemas without explicit authorization.
- Never generate replacement production secrets, rotate credentials, or expose secrets in logs/reports/chat.
- Never weaken OIDC `RS256`, OCI KMS, or DB role separation (`nexus_admin` strictly out-of-band).
- Preserve the Stage 3J.1 / 3K offline test baseline (`234 passed, 7 skipped`).

---

## 8. Missing Historical Information & Unverified Items

- **External Pre-Workspace Discussions:** Any ChatGPT or off-workspace discussions prior to `2026-11-21T11:07:11Z` or outside `transcript.jsonl` are not present in the repository.
- **Intermediate Stage 3D.1–3D.30 Details:** Only Stage 3D.31–3D.32 and `docs/evidence/phase-3c-4d-*` were inspected in detail; granular 3D.1–3D.30 prompt bodies reside in the middle of the 27 MB `transcript.jsonl` and were not individually expanded.
- **External Infrastructure State:** Real OCI Vault/KMS OCIDs, applied IAM policies, production/staging PostgreSQL (`__nexus_central__` OpenRouter row), Redis JTI store, OIDC IdP endpoints, LiveKit SFU, and Python 3.12 Docker runtime compatibility remain `UNVERIFIED` / `BLOCKED` pending operator handoff.

---

## 9. Roadmap & Next Steps

1. **Complete External Operator Handoff (Stage 3I.6–3I.8):** Supply administrator contacts, populate a deployment-specific copy of `poc/voice-agent/docker/operator-handoff.manifest.json`, and run `validate-manifest --check-oci --json` from an authorized OCI host.
2. **Execute Gated External Acceptance (Stage 3K):** Run `.venv/bin/python -m src.core.external_acceptance` against authorized `postgres`, `redis`, `oci-kms`, `oidc`, `model-manager`, `livekit`, and (opt-in) `media-providers` targets.
3. **Python 3.12 Container & Staging Smoke Acceptance:** Build and verify the Docker Compose stack (`poc/voice-agent/docker/docker-compose.yml`) in a `python:3.12` environment before live pilot activation.
