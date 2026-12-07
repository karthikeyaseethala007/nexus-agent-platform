# Nexus Agent Platform — Remaining Work & Requirements Matrix

**Last Verified:** 2026-12-07 (`SELF-VERIFIED`)
**Offline Baseline (`.venv`, Python 3.14.6):** `288 passed, 7 skipped in 15.07s` (`--ignore-glob='*postgres*' --ignore=tests/test_live_sfu_integration.py --ignore=tests/test_harness2.py`; `21 passed in 0.33s` for `test_redis_isolation_guard.py` + `test_stage3k_external_acceptance.py`; `7 passed in 1.43s` for `test_worker_interrupt_handler.py`).
**Python 3.12 Dependency Compatibility:** **`PASS (Clean Clone + venv312, Python 3.12.14, SELF-VERIFIED)`** (`66 passed` guard/Stage 3K/Phase B; `275 passed, 7 skipped` baseline; temp dir deleted).

## 0. Summary Counts by Status
- **Section 1 Tracked Requirement Rows (`27` total):**
  - `PASS`: **`3`** (`REQ-ADR-000`, `REQ-ADR-001`, `REQ-RM-P1`)
  - `PASS (Offline)`: **`11`** (`REQ-ADR-006`, `007`, `008`, `010`, `012`, `014`, `015`, `REQ-DEC-001/006`, `REQ-RM-P3`, `P5`, `P6`)
  - `PASS (Offline; Independent Review Required)`: **`2`** (`REQ-ADR-021/022`, `REQ-PG-DESTRUCTIVE-GUARD`)
  - `PASS (Clean Clone, SELF-VERIFIED)`: **`1`** (`REQ-DEC-007`)
  - `PASS (LOCAL SCRATCH, SELF-VERIFIED, SAME-AGENT DBA) / BLOCKED (Infra)`: **`1`** (`REQ-ADR-009/019`)
  - `BLOCKED (Infra)`: **`9`** (`REQ-ADR-002/013`, `003/011/017`, `004`, `005/018`, `016/020`, `REQ-DEC-003`, `REQ-RM-P2`, `P4-VOICE`, `P7`)
- **Section 2 Deferred Items:** **`3`** (Phase 4 WhatsApp Business Cloud API, Phase 6 autonomous production patching, live cloud provisioning & paid provider smoke calls)
- **Combined Total:** `18` passing/offline-or-local-verified (`1` partial local scratch + infra blocked), `9` blocked, `3` deferred (`30` items).

---

## 1. Requirements Matrix (Architecture, Decisions & Roadmap)

| ID | Source | Code | Test / Evidence | Status |
| :--- | :--- | :--- | :--- | :--- |
| **REQ-ADR-000** | `technology-decisions.md` (`ADR-000`) | `LICENSE`, `README.md`, `src/tools/n8n_bridge.py` | Apache 2.0 `LICENSE` separate from n8n; `tests/test_n8n_integration.py` | `PASS` |
| **REQ-ADR-001** | `technology-decisions.md` (`ADR-001`) | `src/tools/n8n_bridge.py`, `src/core/conversational_execution.py` | `tests/test_n8n_integration.py`, `tests/test_stage3h2_conversational_execution.py` | `PASS` |
| **REQ-ADR-002 / 013** | `ADR-002`, `ADR-013` (PG16 + `pgvector`; ephemeral Redis) | `src/core/model_persistence.py`, `src/core/auth.py`, `src/core/redis_guard.py` | Live ephemeral `redis:7-alpine` (`redis@sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe`) scratch `--group redis --redis-mode scratch` `PASS` (`exit_code=0`) + 5/5 negative checks refused (`SELF-VERIFIED`); live PG16+`pgvector` & prod Redis `BLOCKED` | `BLOCKED (Infra)` |
| **REQ-ADR-003 / 011 / 017** | `ADR-003`, `ADR-011`, `ADR-017`, `DEC-005` (OCI + Hetzner topology) | `infra/terraform/*.tf`, `poc/voice-agent/docker/` | Declarative IaC/Compose templates present; cloud provisioning `BLOCKED` | `BLOCKED (Infra)` |
| **REQ-ADR-004** | `ADR-004` (Caddy TLS / Cloudflare Tunnel) | `poc/voice-agent/docker/Caddyfile`, `docker-compose.yml` | Static config present; live container startup `BLOCKED` | `BLOCKED (Infra)` |
| **REQ-ADR-005 / 018** | `ADR-005`, `ADR-018`, `DEC-008`, `DEC-009` (Model Manager & OpenRouter) | `src/core/model_manager.py`, `model_adapters.py`, `openrouter_accounting.py` | Mocked `httpx.MockTransport` tests pass; live `__nexus_central__` DB + OpenRouter `BLOCKED` | `BLOCKED (Infra)` |
| **REQ-ADR-006** | `ADR-006` (Standalone Operator UI) | `src/web/static/platform.{html,js,css}`, `ops.html`, `agents.html`, `chat.html` | `tests/test_stage3f5_frontend.py`, `tests/test_stage3h5_control_plane_ui.py`, `node --check` (`JS_SYNTAX_OK`) | `PASS (Offline)` |
| **REQ-ADR-007** | `ADR-007` (Mandatory HITL approval gate) | `src/core/conversational_execution.py`, `src/web/server.py` | `tests/test_stage3h2_conversational_execution.py`, `tests/test_stage3h5_control_plane_ui.py` | `PASS (Offline)` |
| **REQ-ADR-008** | `ADR-008` (Controlled sub-agent delegation) | `src/core/multi_agent.py`, `src/core/agent_workspace.py` | `tests/test_multi_agent_integration.py`, `tests/test_stage3f1_hardening.py`, `tests/test_stage3f2_durability.py` | `PASS (Offline)` |
| **REQ-ADR-009 / 019** | `ADR-009`, `ADR-019` (Multi-tenant RLS & idempotency) | `src/core/model_persistence.py`, `src/core/schema_migrations.py` | Local PG16 scratch (`2026-12-06`): `--group postgres` (`exit_code=0`, `PASS: 1`), 6-file direct run (`34 passed`, `0 skipped`), and `test_phase2c_fault_injection.py` (`7 passed`, `4` on `backend=postgres (verified scratch DB)`); offline fault-injection uses SQLite (`7 passed`); live prod/remote DB `BLOCKED` | `PASS (LOCAL SCRATCH, SELF-VERIFIED, SAME-AGENT DBA) / BLOCKED (Infra)` |
| **REQ-ADR-010** | `ADR-010` (Channel-agnostic runtime) | `src/core/session.py`, `src/core/text_agent.py`, `src/core/conversational_execution.py` | `tests/test_stage3h2_conversational_execution.py`, `tests/test_livekit_browser_voice.py` | `PASS (Offline)` |
| **REQ-ADR-012** | `ADR-012` (Workload segregation) | `src/core/livekit_worker.py`, `src/core/media_worker.py`, `src/web/server.py` | `tests/test_stage3g2_media_worker.py`, `tests/test_stage3h1_agent_to_media.py` | `PASS (Offline)` |
| **REQ-ADR-014** | `ADR-014` (Exotel WSS & telecom compliance) | `src/telephony/exotel_adapter.py`, `exotel_stream_handler.py`, `compliance.py` | `tests/test_exotel_adapter.py`, `tests/test_exotel_voice_stream.py`, `tests/test_telecom_compliance.py` | `PASS (Offline)` |
| **REQ-ADR-015** | `ADR-015` (Planning budget cap) | `src/voice_engine/qualification_guardrails.py`, `openrouter_accounting.py` | `tests/test_speech_providers.py`, `tests/test_stage3f1_hardening.py` | `PASS (Offline)` |
| **REQ-ADR-016 / 020** | `ADR-016`, `ADR-020`, `DEC-002`, `DEC-004` (AES-256-GCM + OCI KMS) | `src/core/kms.py`, `src/core/security.py`, `src/core/config_recovery.py` | `tests/test_security_remediation.py`, `tests/test_stage3i2_config_recovery.py` (live OCI `BLOCKED`) | `BLOCKED (Infra)` |
| **REQ-ADR-021 / 022** | `ADR-021`, `ADR-022` (Runtime/Maint/Migration DB separation & principal approvals) | `src/core/db_config.py`, `src/core/maintenance_runner.py`, `src/core/role_provisioning.py` | `tests/test_security_remediation.py`, `tests/test_postgres_isolation_guard.py` (`30 passed` w/ Stage 3K; `36 passed` w/ Redis guard) | `PASS (Offline; Independent Review Required)` |
| **REQ-DEC-001 / 006** | `DEC-001`, `DEC-006` (FastAPI/Uvicorn ASGI + internal `:9090` metrics) | `src/web/server.py`, `src/core/observability.py` | `tests/test_phase2d_observability.py`, `tests/test_stage3h5_control_plane_ui.py` | `PASS (Offline)` |
| **REQ-DEC-003** | `DEC-003` (Keycloak OIDC `RS256` + Redis JTI revocation) | `src/core/auth.py` | `tests/test_security_remediation.py`; live OIDC/Redis `BLOCKED` in `external_acceptance.py` | `BLOCKED (Infra)` |
| **REQ-DEC-007** | `DEC-007` (Python 3.12 runtime compatibility) | `requirements.txt`, `poc/voice-agent/pyproject.toml` | Clean-clone `venv312` (`Python 3.12.14`, `c5e6151`, `SELF-VERIFIED`): `66 passed` (guard/Stage 3K/Phase B) + `275 passed, 7 skipped` (offline baseline); temp dir deleted | `PASS (Clean Clone, SELF-VERIFIED)` |
| **REQ-PG-DESTRUCTIVE-GUARD** | Stage 3L.2+ (Destructive-test opt-in & scratch marker) | `src/core/db_config.py`, `src/core/external_acceptance.py`, all 6 `*postgres*` test files | `tests/test_postgres_isolation_guard.py` (`30 passed` w/ Stage 3K; `36 passed` w/ Redis guard; `NEXUS_ALLOW_DESTRUCTIVE_TEST_DB=1` + fake-conn marker check) | `PASS (Offline; Independent Review Required)` |
| **REQ-RM-P1** | `roadmap.md` Phase 1 (Architecture & Governance) | `README.md`, `LICENSE`, `SECURITY.md`, `CHANGELOG.md`, `docs/architecture/*` | Repo files verified on disk | `PASS` |
| **REQ-RM-P2** | `roadmap.md` Phase 2 (Day-1 Docker/PG/n8n/Caddy stack) | `poc/voice-agent/docker/*` | Static manifests present; live stack startup `BLOCKED` | `BLOCKED (Infra)` |
| **REQ-RM-P3** | `roadmap.md` Phase 3 (AI Engine, Model Manager, Memory) | `src/core/model_manager.py`, `mem0_adapter.py` | `tests/test_mem0_integration.py`, `tests/test_stage3h4_real_agent_execution.py` (offline/mocked) | `PASS (Offline)` |
| **REQ-RM-P4-VOICE** | `roadmap.md` Phase 4 (Voice & Telephony) | `src/core/livekit_agent.py`, `src/core/livekit_worker.py`, `src/telephony/*`, `src/speech/*` | `tests/test_phase2a_livekit_runtime.py`, `tests/test_livekit_browser_voice.py`, `tests/test_worker_interrupt_handler.py` (`7 passed`), `tests/test_twilio_*.py`; Phase C.11 (`SELF-VERIFIED`, `mock STT/TTS, local_dev KMS, non-strict http JWKS`): `--group livekit --json` `5 passed, 2 skipped in 5.37s` (`external_acceptance.py` counts skipped tests as `PASS`); **C.7 correction:** earlier C.7 frames were silence keepalive frames (`peak == 0`); audible audio (`NEXUS_ACCEPTANCE_REAL_AUDIO=1`), `interrupt-to-silence` time, and `30 ms` / `120 ms` requirements are `NOT_RUN` pending real/tone TTS and native-host benchmark; strict HTTPS, real providers, real OCI KMS, and prod stack NOT verified | `BLOCKED (Infra)` |
| **REQ-RM-P5** | `roadmap.md` Phase 5 (Agent Ecosystem & MCP Layer) | `src/core/agent_library.py`, `src/tools/mcp_bridge.py`, `agent_reach_adapter.py` | `tests/test_mcp_tools.py`, `tests/test_stage3d14_2_mcp_discovery_isolation.py`, `tests/test_stage3h10_stabilization.py` | `PASS (Offline)` |
| **REQ-RM-P6** | `roadmap.md` Phase 6 (Reliability, Recovery & HITL) | `src/core/config_recovery.py`, `src/core/external_acceptance.py`, `src/telephony/circuit_breaker.py` | `tests/test_phase2c_fault_injection.py`, `tests/test_stage3i2/4/5_*.py`, `tests/test_stage3k_external_acceptance.py` | `PASS (Offline)` |
| **REQ-RM-P7** | `roadmap.md` Phase 7 (Dashboard, Hardening & Release) | `src/web/*`, `docs/*` | `tests/test_stage3f5_frontend.py`, `tests/test_stage3f6_e2e_journeys.py`; live soak/external acceptance `BLOCKED` | `BLOCKED (Infra)` |

---

## 2. Deferred Items (Require Explicit Approval)
- **Phase 4 WhatsApp Business Cloud API:** Planned in `docs/architecture/roadmap.md`; not implemented.
- **Phase 6 Autonomous Production Patching:** Deferred behind human cryptographic approval gates (`ADR-007`).
- **Live Cloud Provisioning & Paid Provider Smoke Calls:** Blocked on operator authorization (`--allow-paid-provider-calls`, Terraform/Docker execution).

---

## 3. Operator Procedure: Ephemeral Scratch Database Marker
Before running any Postgres acceptance tests (`NEXUS_ALLOW_DESTRUCTIVE_TEST_DB=1` against `127.0.0.1:5433/nexus_integration_test`), an operator must create the marker table and row on the ephemeral scratch database (tests never create it):
```sql
CREATE TABLE IF NOT EXISTS nexus_scratch_marker (
    marker_key TEXT PRIMARY KEY,
    marker_value TEXT NOT NULL
);
INSERT INTO nexus_scratch_marker (marker_key, marker_value)
VALUES ('isolated_integration_test', 'NEXUS_EPHEMERAL_SCRATCH_DB')
ON CONFLICT (marker_key) DO UPDATE SET marker_value = EXCLUDED.marker_value;
GRANT SELECT ON nexus_scratch_marker TO nexus_app, nexus_maintenance;
```
