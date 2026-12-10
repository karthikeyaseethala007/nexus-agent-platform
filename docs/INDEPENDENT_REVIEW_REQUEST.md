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

### Group D — LiveKit Worker DataChannel Interrupt Handler & Hardening (Phase C.10 & C.12, Unreviewed)
- **Commits:** `ca35f61`, `b772bdd`
- **Command:**
  ```bash
  git diff ca35f61^..b772bdd -- poc/voice-agent/src/ poc/voice-agent/tests/
  ```
- **Files:**
  - `poc/voice-agent/src/core/livekit_worker.py` (`build_interrupt_data_handler`, `agent.room = ctx.room`, `data_received` + `participant_connected` wiring, strong `tracked_tasks` set w/ `done_callback`, `coro.close()` on scheduler error)
  - `poc/voice-agent/tests/test_worker_interrupt_handler.py` (`9` offline unit tests)
- **Security Properties & Findings to Check:**
  1. **Prior `agent.room` defect fixed in `ca35f61`:** Before `ca35f61`, `LiveKitVoiceAgent.__init__` initialized an unconnected `rtc.Room()`, and `nexus_voice_entrypoint` (`0b3e9b87`) connected `ctx.room` without setting `agent.room = ctx.room`, so `publish_sanitized_data_packet` raised `LIVEKIT_ROOM_DISCONNECTED` even on VAD barge-in. `ca35f61` sets `agent.room = ctx.room`.
  2. **First-participant caller-binding limitation:** Because `POST /api/v1/sessions` `dispatch_payload` does not include `caller_identity`, `livekit_worker.py` binds `caller_identity` to the first non-agent participant in `ctx.room.remote_participants` (at startup) or `participant_connected`. It ignores agent (`nexus-agent-*`), local participant, `None`, and any second participant.
  3. `1 KB` (`1024` bytes) payload cap and strict JSON schema (`isinstance(parsed, dict)` and `parsed.get("event") == "interrupt"`).
  4. Per-session sliding-window rate limit (`5` per `1.0s`); excess dropped.
  5. Exception isolation & task lifecycle (`b772bdd`): never raises out of `on_data_received` or `_dispatch_interrupt`, logs only exception type name (zero raw payloads), holds strong references in `tracked_tasks` with `add_done_callback(tracked_tasks.discard)`, and closes `coro` if `schedule(coro)` raises.
  6. Idempotent and safe when idle (`ConversationState.LISTENING` / not speaking).
  7. **Compliance Question (Recording Disclosure — Part 4 Read-Only):** `VoiceSession.start()` speaks `disclosure_message` synchronously inside `agent.connect_and_start()` **before** `ctx.connect()` and `publish_track(agent.audio_track)`. Because `rtc.AudioSource` has a `1000 ms` buffer (`queue_size_ms=1000`) and no caller is subscribed yet, audio spoken before `publish_track` / WebRTC subscription does **not** reliably reach a caller who joins later (`NO` / `UNKNOWN` for tail). Must be re-tested with tone or real TTS.
- **Exercising Tests:**
  - `pytest tests/test_worker_interrupt_handler.py -v` (`9 passed in 1.62s`)
  - Offline baseline: `291 passed, 7 skipped in 13.17s`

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

---

## 2. Phase D.1 Commits (Group F — Unreviewed)

- **Commits:** `fbc49f8`, `cfa864a`, `3ca3185` (`81c9f7e..HEAD`)
- **Command:**
  ```bash
  git diff 81c9f7e..HEAD -- poc/voice-agent/src/ poc/voice-agent/tests/ tests/
  ```
- **Files:**
  - **Commit `fbc49f8` (Deferred Disclosure & Pre-Disclosure Inbound Audio Gating):** `poc/voice-agent/src/core/{session,livekit_agent,livekit_worker}.py`, `poc/voice-agent/tests/test_worker_interrupt_handler.py` (`19 passed`).
  - **Commit `cfa864a` (Phase 1 Voice Runtime Consolidation):** `poc/voice-agent/src/core/{transport,qualification_guardrails,openrouter_accounting,config_schema,model_manager}.py`, `poc/voice-agent/src/speech/{factory,cartesia_tts}.py`, `poc/voice-agent/src/voice_engine/{__init__,contracts,openrouter_accounting,qualification_guardrails}.py`, `poc/voice-agent/tests/test_voice_engine_import_boundary.py` (`4 passed`).
  - **Commit `3ca3185` (`isolated_telephony_pg` Fixture Guard):** `tests/test_p04_telephony_webhooks_and_sessions.py` (`7 passed, 2 skipped`).
- **Security Properties to Check:**
  - Pre-disclosure inbound audio frames are dropped (never buffered/replayed to VAD/STT/LLM/recording); DataChannel interrupts are ignored while disclosure is pending/in-progress; truncated/interrupted/cancelled disclosure fails closed and tears down the session; recording consent remains independent of disclosure completion.
  - Relocated `qualification_guardrails.py`, `openrouter_accounting.py`, and `TransportMode` preserve lazy import boundaries (`0` `src.voice_engine` imports in production code) and `DeprecationWarning` isolation via PEP 562 `__getattr__`.
  - `isolated_telephony_pg` enforces `NEXUS_ALLOW_DESTRUCTIVE_TEST_DB=1`, `NEXUS_DB_TEST_URL`, `NEXUS_DB_TEST_MAINT_URL`, `assert_isolated_test_db_url`, and `assert_scratch_db_marker_on_connection` without falling back to `NEXUS_DB_RUNTIME_URL`/`NEXUS_DB_MIGRATION_URL`.
- **Known Limitations:** Live audible SFU playback (`NEXUS_ACCEPTANCE_REAL_AUDIO=1`), `CarrierMediaSessionRunner` (`src/telephony/media_runtime.py` uses `disclosure_message=""` with no deferred disclosure gate), root `tests/test_p04_*` synthetic fixture strings, and Python 3.12 runtime `pytest` remain `NOT_RUN` / unverified.
