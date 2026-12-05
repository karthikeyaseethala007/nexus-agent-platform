# Nexus Agent Platform — Remaining Work & Requirements Matrix

**Last Verified:** 2026-12-05  
**Current Offline Baseline (`.venv`, Python 3.14.6):** `246 passed, 7 skipped in 11.41s` (`SELF-VERIFIED`) + `7 passed` in `test_postgres_isolation_guard.py` (`20 passed in 0.09s` with `test_stage3k_external_acceptance.py`).  
**Approval State:** `A1=NO` (blank in prompt — no temporary Python 3.12 virtualenv/installs permitted).

---

## 1. Requirements Matrix

| ID | Source | Code | Test | Evidence | Status |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **REQ-SEC-PG-GUARD** | Section 5 (Postgres safety) | `src/core/db_config.py`, `src/core/external_acceptance.py`, all 6 `*postgres*` / stress test files | `tests/test_postgres_isolation_guard.py`, `tests/test_stage3k_external_acceptance.py` | `20 passed in 0.09s` (`SELF-VERIFIED`); blocks DNS/non-loopback, non-5433 port, query params, `PG*` vars, multi-host URLs, and runtime/maint/migration collisions | `PASS (Offline; Independent Review Required)` |
| **REQ-DEPS-PY312** | Section 5 (Dependencies) | `requirements.txt`, `poc/voice-agent/pyproject.toml` | AST import scan + `tomllib` check | `TOML_OK`; declared `oci`, `redis`, `uvicorn`, `psycopg-pool`, `mem0ai`, `feedparser`, `yt-dlp`, `numpy`, `respx`, etc. | `PASS (Declared)` |
| **REQ-PY312-VERIFY** | Section 5 & 10 (Python 3.12) | `requirements.txt`, `poc/voice-agent/pyproject.toml` | Offline baseline in Python 3.12 | Blocked because `A1=NO` (no temp Python 3.12 env permitted) | `BLOCKED (A1=NO)` |
| **REQ-CORE-PLATFORM** | Roadmap / Stages 3A–3J.1 + Harness 2 | `src/web/server.py`, `src/core/*`, `src/tools/*`, `src/speech/*`, `src/telephony/*`, `src/voice_engine/*`, `src/harness2/*` | `tests/` (offline suite) | `246 passed, 7 skipped in 11.41s` (`SELF-VERIFIED`, `.venv` Python 3.14.6) | `PASS (Offline)` |
| **REQ-EXT-POSTGRES** | Stage 3K / Roadmap Phase 2–3 | `src/core/external_acceptance.py`, 6 `*postgres*` test files | `postgres` acceptance group | `BLOCKED` (`isolated_test_db_url`, `isolated_test_maint_url` missing) | `BLOCKED (Infra)` |
| **REQ-EXT-REDIS** | Stage 3K / `DEC-003` | `src/core/auth.py` (`RedisJTIRevocationStore`) | `redis` acceptance group | `BLOCKED` (`NEXUS_REDIS_URL` missing) | `BLOCKED (Infra)` |
| **REQ-EXT-OCI-KMS** | Stage 3K / `DEC-002`, `3I` | `src/core/kms.py`, `src/core/config_recovery.py` | `oci-kms` acceptance group | `BLOCKED` (`NEXUS_KMS_BACKEND`, Vault/KMS OCIDs, OCI auth missing) | `BLOCKED (Infra)` |
| **REQ-EXT-OIDC** | Stage 3K / `DEC-003` | `src/core/auth.py` (`build_keycloak_authenticator_from_env`) | `oidc` acceptance group | `BLOCKED` (`NEXUS_OIDC_ISSUER`, `JWKS_URL`, Redis missing) | `BLOCKED (Infra)` |
| **REQ-EXT-MODEL-MGR** | Stage 3K / `DEC-008`, `DEC-009` | `src/core/model_persistence.py` (`__nexus_central__`) | `model-manager` acceptance group | `BLOCKED` (`NEXUS_DB_RUNTIME_URL`, `oci-kms` missing) | `BLOCKED (Infra)` |
| **REQ-EXT-LIVEKIT** | Stage 3K / Phase 2A, 3C | `src/core/livekit_agent.py`, `tests/test_live_sfu_integration.py` | `livekit` acceptance group | `BLOCKED` (`LIVEKIT_*`, `NEXUS_ACCEPTANCE_LIVE_SFU=1` missing) | `BLOCKED (Infra)` |
| **REQ-EXT-MEDIA** | Stage 3K / Phase 3C | `src/speech/*`, `src/core/media_providers.py` | `media-providers` acceptance group | `BLOCKED` (`--allow-paid-provider-calls` & provider keys missing) | `BLOCKED (Paid Opt-In)` |

---

## 2. Deferred Items (Require Explicit Approval to Implement)
- **Phase 4 WhatsApp Business Cloud API:** Planned in `docs/architecture/roadmap.md`; deferred.
- **Phase 6 Autonomous Production Patching:** Deferred behind human cryptographic approval gates (`ADR-008`).
- **Docker / OCI / Hetzner Provisioning & Live Compose Stack:** `infra/terraform/*.tf` and `poc/voice-agent/docker/docker-compose.yml` exist as declarative templates; execution requires explicit infrastructure authorization.
