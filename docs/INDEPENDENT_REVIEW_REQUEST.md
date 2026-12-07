# Independent Security & Code Review Request

**Date:** 2026-12-07
**Branch:** `main`
**Scope:** Unreviewed local commits (and prior PG scratch commits listed for completeness) — zero secrets or URLs included.

---

## 1. Commit Groups & Exact `git diff` Commands

### Group A — PostgreSQL Scratch Guard & Maintenance URL Hardening
*(Previously reviewed `APPROVED` by subagent `305d5a5e`; included per review-package checklist.)*
- **Commits:** `d1fb2c0`, `382c8ca`, `366c973`, `d21fa3d`
- **Command:**
  ```bash
  git diff d1fb2c0^..d21fa3d -- poc/voice-agent/src/ poc/voice-agent/tests/
  ```
- **Files:**
  - `poc/voice-agent/src/core/db_config.py`
  - `poc/voice-agent/src/core/model_persistence.py`
  - `poc/voice-agent/src/telephony/persistence.py`
  - `poc/voice-agent/tests/conftest.py`
  - `poc/voice-agent/tests/test_phase2c_fault_injection.py`
  - `poc/voice-agent/tests/test_postgres_isolation_guard.py`
- **Security Properties to Check:**
  - `validate_test_db_url_if_destructive` enforces `NEXUS_ALLOW_DESTRUCTIVE_TEST_DB=1`, loopback, port `5433`, `nexus_integration_test`, `PG*` env blocking, and same-connection `nexus_scratch_marker` verification before any write or `TRUNCATE`.
  - No fallback to runtime/maintenance/migration URLs in test fixtures or `privileged_service_context`.
- **Exercising Tests:**
  - `pytest tests/test_postgres_isolation_guard.py tests/test_stage3k_external_acceptance.py -q`
  - `pytest tests/test_phase2c_fault_injection.py -q`

---

### Group B — Redis Scratch Guard, Cross-DB Collision & Read-Only Mode (Unreviewed)
- **Commits:** `13f5b62`, `fab35ba`
- **Command:**
  ```bash
  git diff 13f5b62^..fab35ba -- poc/voice-agent/src/ poc/voice-agent/tests/
  ```
- **Files:**
  - `poc/voice-agent/src/core/redis_guard.py`
  - `poc/voice-agent/src/core/external_acceptance.py`
  - `poc/voice-agent/tests/test_redis_isolation_guard.py`
  - `poc/voice-agent/tests/test_stage3k_external_acceptance.py`
- **Security Properties to Check:**
  - `assert_isolated_test_redis_url` enforces `NEXUS_ALLOW_DESTRUCTIVE_TEST_REDIS=1`, loopback (`127.0.0.1`, `[::1]`, `[::ffff:127.0.0.1]`, `localhost`), port `16379`, and rejects `db=`/query overrides, `unix://`, and malformed multi-`@` authority tricks.
  - Collision checks compare `(normalized_host, port)` across all protected Redis vars (`NEXUS_REDIS_URL`, `REDIS_URL`, `NEXUS_PROD_REDIS_URL`, `NEXUS_STAGING_REDIS_URL`, `LIVEKIT_REDIS_URL`, `LIVEKIT_REDIS_ADDRESS`, `REDIS_ADDRESS`) regardless of database index.
  - `assert_scratch_redis_marker_on_client` verifies `nexus:scratch_marker` before any write (`setex`/`delete`), causing zero writes on missing/mismatched marker.
  - `--redis-mode readonly` performs non-mutating `PING`/`EXISTS` only; `oidc` group does not depend on removed `redis_url` prereq name.
  - Redaction ensures no Redis credentials or URLs appear in harness output or exceptions.
- **Exercising Tests:**
  - `pytest tests/test_redis_isolation_guard.py tests/test_stage3k_external_acceptance.py -q` (`21 passed`)
  - Live ephemeral `redis:7-alpine` scratch acceptance + 5 negative checks (`exit_code=0` positive, `exit_code=2`/`1` negative).

---

### Group C — Spec-Kit Scaffolding & Ignore Hygiene (Unreviewed)
- **Commits:** `b08f801`, `bf35d62`
- **Command:**
  ```bash
  git diff b08f801^..b08f801 -- .gitignore && git show --stat bf35d62
  ```
- **Files:**
  - `.gitignore` (`nexus_review.diff` ignored)
  - `.specify/**` (Spec-Kit CLI v1.4.8 Antigravity `agy` scaffold; `.agents/` kept ignored)
- **Security Properties to Check:**
  - Zero edits to `GEMINI.md` (`sha256` unchanged) or `.agents/skills/gstack*` symlinks.
  - No `git` extension installed; no network calls or auto-approval flags in `.specify/scripts/` or `.specify/workflows/`.
  - `gitleaks --redact` clean on `.specify/`.
- **Exercising Checks:**
  - `gitleaks detect --no-git --source=.specify --redact` (`no leaks found`)
  - `git check-ignore -v .agents/skills/speckit-specify/SKILL.md`

---

### Group D — LiveKit Worker DataChannel Interrupt Handler (Phase C.10, Unreviewed)
- **Commits:** `ca35f61`
- **Command:**
  ```bash
  git diff ca35f61^..ca35f61 -- poc/voice-agent/src/ poc/voice-agent/tests/
  ```
- **Files:**
  - `poc/voice-agent/src/core/livekit_worker.py` (`build_interrupt_data_handler`, `agent.room = ctx.room`, `data_received` + `participant_connected` wiring)
  - `poc/voice-agent/tests/test_worker_interrupt_handler.py` (`7` offline unit tests)
- **Security Properties to Check:**
  1. Caller-only binding: accepts `"interrupt"` only from the session's bound caller participant; ignores agent (`nexus-agent-*`), local participant, `None`, and any second participant.
  2. `1 KB` (`1024` bytes) payload cap and strict JSON schema (`isinstance(parsed, dict)` and `parsed.get("event") == "interrupt"`).
  3. Per-session sliding-window rate limit (`5` per `1.0s`); excess dropped.
  4. Exception isolation: never raises out of `on_data_received` or `_dispatch_interrupt`; logs only exception type name.
  5. Idempotent and safe when idle (`ConversationState.LISTENING` / not speaking).
  6. Zero logging of raw payloads or full identities.
- **Exercising Tests:**
  - `pytest tests/test_worker_interrupt_handler.py -v` (`7 passed in 1.43s`)
  - Offline baseline: `288 passed, 7 skipped in 16.10s`

---

### Group E — Status Documentation, Owner Matrix, Demo Checklist & Phase C.3–C.10 Docs (Unreviewed)
- **Commits:** `b43de1a`, `74502bb`, `c45a94b`, plus the Phase C.3 review-package & status-doc commits created after this file
- **Command:**
  ```bash
  git diff b43de1a^..HEAD -- docs/
  ```
- **Files:**
  - `docs/EXTERNAL_ACCEPTANCE_OWNERS.md`
  - `docs/DEMO_CHECKLIST.md`
  - `docs/SPEC_KIT_INSTALL.md`
  - `docs/INDEPENDENT_REVIEW_REQUEST.md`
  - `docs/REMAINING_WORK.md`, `docs/FINAL_ACCEPTANCE_REPORT.md`, `docs/STAGE_3L_READINESS.md`, `docs/AUTONOMOUS_PROGRESS.md`
- **Security Properties to Check:**
  - Every self-executed check is labelled `SELF-VERIFIED`; `BLOCKED` and `FAIL` results are never reported as `PASS`.
  - Zero secrets, passwords, or private URLs in documentation (`gitleaks --redact` clean).
- **Exercising Checks:**
  - `gitleaks detect --no-git --source=<doc> --redact` on each changed file.
