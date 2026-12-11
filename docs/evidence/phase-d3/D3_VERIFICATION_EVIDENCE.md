# Phase D.3 Verification Evidence

**Date:** 2026-12-10  
**Repository:** `/Users/karthikeya.s/Documents/agent`  
**Branch:** `main`  
**Base HEAD Commit:** `ab9015046d63c25396bebcb336dee185b433354b` (`ab90150`)  
**Working Tree State:** D.3 changes remain **uncommitted**; zero commits, pushes, or resets performed.  
**Independent Review Status:** `PENDING`  
**Compliance / Production Approval Status:** `BLOCKED` / `NOT READY`

---

## 1. Repository State & Changed Files (Relative to `ab90150`)

### Modified Tracked Files (D.3 Scope)
- `poc/voice-agent/src/core/session.py` (`16 ++--`, `+11/-5`)
- `poc/voice-agent/src/telephony/media_runtime.py` (`49 ++++++++--`, `+39/-8`)
- `tests/conftest.py` (`120 ++++++++++++++++++++-----`, `+100/-26`)

### Pre-Existing Unrelated Modified Tracked File
- `.specify/memory/constitution.md` (`65 +++++++-------`) — untouched by D.3/D.4.

### Newly Created Untracked Test Files (D.3 Scope)
- `poc/voice-agent/tests/test_phone_disclosure_and_speak_auth.py` (8 offline tests)
- `tests/test_root_pg_fixture_isolation.py` (6 offline tests)

### Preserved Patch Artifacts
- `docs/evidence/phase-d3/phone_disclosure.diff` (`git diff ab90150 -- poc/voice-agent/src/core/session.py poc/voice-agent/src/telephony/media_runtime.py`)
- `docs/evidence/phase-d3/root_pg_isolation.diff` (`git diff ab90150 -- tests/conftest.py`)

---

## 2. Section A — Phone Disclosure & Speak Authorization

- **Diff Artifact:** `docs/evidence/phase-d3/phone_disclosure.diff`
- **Summary of Changes:**
  - `poc/voice-agent/src/core/session.py`: Added `_DISCLOSURE_SPEAK_AUTH: contextvars.ContextVar[bool]` so `VoiceSession.speak()` permits pre-disclosure speech **only** when `self._disclosure_in_progress and _DISCLOSURE_SPEAK_AUTH.get()` (set exclusively inside `play_disclosure()`). Restored `not self.disclosure_satisfied` gating in `process_user_turn()` and `_maybe_checkpoint_stt_usage()`.
  - `poc/voice-agent/src/telephony/media_runtime.py`: Added `DEFAULT_PHONE_DISCLOSURE_MESSAGE = "This call is conducted by artificial intelligence and may be recorded."`, `disclosure_message` and `recording_consent_granted` parameters on `CarrierMediaSessionRunner.__init__` (failing closed with `ConfigurationError` on empty disclosure), `_disclosure_required_before_capture = True`, deferred `play_disclosure()` execution in `start()`, and `_inbound_capture_permitted()` gating `_on_inbound_pcm16()` and `_inbound_pump_loop()`.
- **Test Command (re-verified in D.4):**
  - Working directory: `/Users/karthikeya.s/Documents/agent/poc/voice-agent`
  - Command: `.venv/bin/pytest -q tests/test_phone_disclosure_and_speak_auth.py`
  - Result: `8 passed in 2.38s` (`exit_code=0`; D.3 run: `8 passed in 2.22s`) — **SELF-VERIFIED (OFFLINE)**
- **Verified Behaviors (Mocked/Offline):**
  - Inbound PCM16 frames arriving before `play_disclosure()` completes are rejected and never forwarded to `handle_user_audio_chunk()` or STT.
  - When `recording_consent_granted=False` (declined/not granted), inbound audio capture and STT remain blocked even after disclosure playback.
  - Ordinary `VoiceSession.speak()` calls during `_disclosure_in_progress` are blocked unless invoked from `play_disclosure()` with `_DISCLOSURE_SPEAK_AUTH` active.
- **Not Verified:** Live carrier audio delivery over Exotel/Twilio PSTN/WebSocket streams (`NOT_RUN`).

---

## 3. Section B — Root PostgreSQL Fixture Isolation & Canary Verification

- **Diff Artifact:** `docs/evidence/phase-d3/root_pg_isolation.diff`
- **Summary of Changes (`tests/conftest.py`):**
  - Removed default database connection strings from `pytest_configure`.
  - Added session-scoped `autouse=True` fixture `enforce_root_pg_isolation_guard` wrapping `psycopg.connect` and `_schema_migrations_mod.apply_schema_migrations` to require `NEXUS_ALLOW_DESTRUCTIVE_TEST_DB=1`, `NEXUS_DB_TEST_URL`, `NEXUS_DB_TEST_MAINT_URL`, `assert_isolated_test_db_url()`, and `assert_scratch_db_marker_on_connection()`.
  - Guarded `ensure_schema_migrations`, `migration_url`, `runtime_url`, and `maintenance_url` so no unguarded connection or migration can run.
- **Focused Isolation Test Command (re-verified in D.4):**
  - Working directory: `/Users/karthikeya.s/Documents/agent`
  - Command: `poc/voice-agent/.venv/bin/pytest -q tests/test_root_pg_fixture_isolation.py tests/test_p04_telephony_webhooks_and_sessions.py`
  - Result: `13 passed, 2 skipped in 1.07s` (`exit_code=0`; D.3 run: `13 passed, 2 skipped in 1.04s`) — **SELF-VERIFIED (OFFLINE)**
- **Canary Listener Verification (D.3 Part 5, `task-18911`):**
  - Mechanism: Accept-and-close Python TCP listener on `127.0.0.1:5433` (never answering PostgreSQL protocol) run across all `104` root `tests/test_*.py` files with `NEXUS_ALLOW_DESTRUCTIVE_TEST_DB` unset.
  - Result:
    ```text
    PORT_5433_FREE
    === ROOT_TESTS (104 files) ===
    ROOT_FILES_WITH_5433_ATTEMPTS (0/104):
    CANARY_LISTENER_STOPPED total_attempts= 0
    PORT_5433_FREE_AFTER
    ```
  - Status: **SELF-VERIFIED (OFFLINE CANARY)**

---

## 4. Section C — Regression Verification & Environment Scope

- **Interpreter & Tooling:** `Python 3.14.6`, `pytest 9.2.0` (`poc/voice-agent/.venv/bin/python`)
- **D.3 Focused Suite:** `77 passed, 2 skipped in 6.05s` (`exit_code=0`) — **SELF-VERIFIED (OFFLINE)**
- **D.3 Offline Baseline (`task-18918`):**
  - Working directory: `/Users/karthikeya.s/Documents/agent/poc/voice-agent`
  - Command: `.venv/bin/pytest -q -m "not integration" --ignore=tests/test_live_sfu_integration.py`
  - Result: `338 passed, 34 skipped in 19.60s` (`exit_code=0`) — **SELF-VERIFIED (OFFLINE)**
  - Exclusions: `-m "not integration"` and `--ignore=tests/test_live_sfu_integration.py`.
- **Checks Explicitly `NOT_RUN` / `BLOCKED`:**
  - Python 3.12 runtime `pytest` execution on D.3 working tree: `NOT_RUN`
  - Live WebRTC / LiveKit real-audio acceptance (`NEXUS_ACCEPTANCE_REAL_AUDIO=1`) & 30 ms / 120 ms native-host benchmarks: `NOT_RUN`
  - Live Exotel/Twilio PSTN/carrier audio delivery: `NOT_RUN`
  - Live PostgreSQL 16 scratch/staging/prod destructive acceptance: `BLOCKED` (not authorized in D.3/D.4)
  - Independent security review & formal compliance approval: `PENDING` / `BLOCKED`

---

## 5. Section D — Secret Hygiene (Gitleaks)

- **Scope:** 5 D.3 modified/created files:
  - `poc/voice-agent/src/core/session.py`
  - `poc/voice-agent/src/telephony/media_runtime.py`
  - `poc/voice-agent/tests/test_phone_disclosure_and_speak_auth.py`
  - `tests/conftest.py`
  - `tests/test_root_pg_fixture_isolation.py`
- **Command:** `gitleaks detect --no-git --source="$f" --redact` per file
- **Result:** `GITLEAKS_D3_CLEAN` (zero leaks found; `--redact` enabled; no `.env` or secret files opened) — **SELF-VERIFIED**
