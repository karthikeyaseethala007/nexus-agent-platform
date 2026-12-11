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

---

## 3. Phase D.3 Uncommitted Remediation (Group G — `PENDING` Independent Review)

- **Base Commit:** `ab90150` (`main`, uncommitted working-tree changes)
- **Evidence & Review Package:**
  - `docs/evidence/phase-d3/D3_INDEPENDENT_REVIEW_PACKAGE.md` (Review A: Phone Disclosure & Consent; Review B: Root PG Test Isolation; Review C: Regression & Scope — all `PENDING`)
  - `docs/evidence/phase-d3/D3_VERIFICATION_EVIDENCE.md`
  - `docs/evidence/phase-d3/phone_disclosure.diff`
  - `docs/evidence/phase-d3/root_pg_isolation.diff`
- **Status:** `PENDING` independent security review; compliance approval `BLOCKED`; live audio / carrier / PG acceptance `NOT_RUN` / `BLOCKED`.

---

## 4. Phase D.6.3 Uncommitted Remediation (Group H — `PENDING` Independent Review)

- **Base Commit:** `ab90150` (`main`); all D.6.3 changes are uncommitted working-tree edits on top of the D.3/D.6/D.6.1 tree above. No commits/pushes made.
- **Evidence:** `docs/evidence/phase-d6-3/D6_3_DISCLOSURE_DELIVERY_REPORT.md`, `docs/evidence/phase-d6-3/EDGE_GAP1_DECISION_BRIEF.md`, `REMAINING_WORK.md`
- **Command:**
  ```bash
  git diff HEAD -- poc/voice-agent/src/core/livekit_agent.py poc/voice-agent/src/core/session.py poc/voice-agent/src/core/db_config.py poc/voice-agent/src/speech/deepgram_stt.py poc/voice-agent/src/speech/cartesia_tts.py poc/voice-agent/src/telephony/media_runtime.py poc/voice-agent/src/telephony/carrier_edge.py poc/voice-agent/src/voice_engine/provider_adapters.py tests/conftest.py
  ```
  plus new untracked files `poc/voice-agent/src/telephony/edge_worker_client.py`, `poc/voice-agent/tests/test_d63_disclosure_delivery.py`, `poc/voice-agent/tests/test_d63_carrier_edge_internal.py`.
- **Security Properties to Check:**
  - Disclosure audio reaches exactly one transport (carrier callback xor LiveKit AudioSource); no silent no-transport success; sink `False`/exception/cancellation fails the speak and keeps the gate closed; production sessions require a transport sink.
  - Gate threshold is transport *accepted/drained* only (LiveKit per-frame capture completion; carrier egress-send completion + queue drain). No remote-playback/audibility claim is made anywhere (C-004 remains `NOT_VERIFIABLE_OFFLINE`).
  - `connect_and_start` initializes media before `session.start()` so non-deferred disclosure has an egress path (Group D item 7 follow-up; live audibility still `NOT_RUN`).
  - Edge consent: producer token is header-only, fresh per connect, never logged; receiver binds tenant/carrier/call/edge_session/generation, enforces monotonic seq **across reconnects** (no reset), replay rejection, control-frame size caps, and fail-closed disconnect/revocation cleanup. External/carrier messages cannot grant consent.
  - ElevenLabs/Cartesia final-frame signaling is payload-independent; empty-only streams cannot satisfy disclosure. Deepgram/Cartesia clean close (1000/1001) is EOF; abnormal closes still surface.
  - PG scratch-marker extraction supports tuple/list/dict rows and fails closed otherwise; no test connects to a database.
  - F-02/F-06 behavior unchanged (no STT/consent policy decided in code).
- **Known Limitations:** EDGE-GAP-1 deployment wiring absent (see decision brief); seq continuity across handle recreation needs durable state; root `test_30_protected_file_hashes_unchanged` fails pending a maintainer hash-baseline decision (9 of 14 pinned files intentionally changed by D.1/D.6/D.6.3).
- **Exercising Tests:**
  - `pytest -q tests/test_d63_disclosure_delivery.py tests/test_d63_carrier_edge_internal.py tests/test_phone_disclosure_and_speak_auth.py tests/test_worker_interrupt_handler.py` (`59 passed`, from `poc/voice-agent`)
  - Offline baseline `pytest -q -m "not integration" --ignore=tests/test_live_sfu_integration.py -rs` (`383 passed, 34 skipped`, exit 0; also verified under Python 3.12.14)
  - Root suite `pytest -q tests -m "not integration"` (`364 passed, 0 failed, 168 skipped, 0 errors`, exit 0; two client-observed barge-in tests are timing-flaky under load)
  - `gitleaks detect --no-git --source=<changed file> --redact --no-banner` (clean on D.6.3 files; legacy test fakes unchanged from HEAD)
- **Status:** `PENDING` independent security review; compliance approval `BLOCKED` (F-02/F-06); live acceptance `NOT_RUN`.
- **Subagent self-review (2026-12-11, not independent approval):** no criticals; 1 High + 4 Medium + 6 Low. Fixed: internal-token endpoint now requires dedicated `edge:token:mint` permission and binds principal subject to `worker_id` (no tenant-user impersonation minting); strict mode refuses plaintext `ws://` token URLs; consent revocation re-syncs to the edge (queue cleared); full outbound queue fails closed instead of silent eviction; `consent_gate` frames must echo full tenant/carrier/call binding; client drops misbound/replayed inbound frames and serializes sends under one sequencer; Deepgram clean-close-before-final surfaces as truncation; room transcript published only after a final chunk. Open by design: M-2 (LiveKit STT consent) is F-02 — WebRTC behavior preserved pending maintainer decision; carrier/phone mode now gates STT on recording consent for parity with the carrier pump (narrow flag, regression-tested both ways); cross-restart seq persistence and live edge deployment remain documented limitations (`EDGE_GAP1_DECISION_BRIEF.md`).
