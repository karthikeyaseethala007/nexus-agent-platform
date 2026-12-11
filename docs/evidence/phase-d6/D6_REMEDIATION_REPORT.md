# Phase D.6 Remediation Report (D.5 Security Findings)

**Date:** 2026-12-10  
**Repository:** `/Users/karthikeya.s/Documents/agent`  
**Branch:** `main`  
**Starting HEAD:** `ab9015046d63c25396bebcb336dee185b433354b` (`ab90150`)  
**Working Tree State:** Uncommitted local remediation (zero commits, pushes, resets, or external acceptance started).  
**Final D.6 Decision:** Local technical remediation complete (`SELF-VERIFIED (OFFLINE)`); release posture remains **`NOT READY`**.

---

## 1. Starting HEAD & Working-Tree State
- **HEAD:** `ab9015046d63c25396bebcb336dee185b433354b` on branch `main`.
- **Pre-existing work preserved:** D.3 uncommitted changes (`session.py`, `media_runtime.py`, `tests/conftest.py`, `test_phone_disclosure_and_speak_auth.py`, `test_root_pg_fixture_isolation.py`), D.4 evidence (`docs/evidence/phase-d3/`, `docs/INDEPENDENT_REVIEW_REQUEST.md`), `.specify/memory/constitution.md`, and all untracked docs/Harness-2 files remain intact.
- **Starting Offline Baseline (`poc/voice-agent`):** `338 passed, 34 skipped in 17.38s` (`exit_code=0`).

---

## 2. D.5 Findings Addressed
- **F-01 [High]:** `CarrierMediaEdge` inbound audio queue and `internal_ws` forwarding bypassed disclosure and recording consent (`poc/voice-agent/src/telephony/carrier_edge.py`).
- **F-03 [Medium]:** Empty or silently truncated TTS streams without exceptions could mark `VoiceSession._last_speak_completed = True` (`poc/voice-agent/src/core/session.py`).
- **F-04 [Medium]:** `LiveKitVoiceAgent.speak_text_to_room()` and `_stream_speech_loop()` bypassed `disclosure_satisfied` (`poc/voice-agent/src/core/livekit_agent.py`).
- **F-05 [Medium]:** `VoiceSession.speak()` swallowed external `CancelledError` without cancelling `_speak_task`, and `_DISCLOSURE_SPEAK_AUTH` (`bool`) could be inherited by child tasks via `asyncio.create_task()` (`poc/voice-agent/src/core/session.py`).
- **F-07 [Low]:** `server.py` called `await runner.start()` (sending outbound disclosure) before `await websocket.accept()` (`poc/voice-agent/src/web/server.py`).
- **B-01 [Medium]:** `psycopg.Connection.connect`, `psycopg.AsyncConnection.connect`, `psycopg_pool.ConnectionPool`, and `AsyncConnectionPool` bypassed `enforce_root_pg_isolation_guard` (`tests/conftest.py`).
- **B-02 [Medium]:** `_guarded_connect` forwarded unvalidated `**kwargs` (`host`, `port`, `dbname`, etc.) to `orig_connect` (`tests/conftest.py`).
- **B-03 [Low]:** Pre-bound `from src.core.schema_migrations import apply_schema_migrations` bypassed `_guarded_apply_migrations` (`tests/conftest.py`).
- **B-04 [Low]:** `_guarded_connect` left non-autocommit connections in `INTRANS` after `assert_scratch_db_marker_on_connection` (`tests/conftest.py`).

---

## 3. Files Modified & Exact Change Summaries
- [carrier_edge.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/telephony/carrier_edge.py) (`+25/-4` in D.6): Added `disclosure_satisfied: bool = False`, `recording_consent_granted: bool = False`, and `is_inbound_capture_permitted()` on `ActiveEdgeHandle`; gated `_enqueue_inbound()` and both `internal_ws` forwarding loops on `is_inbound_capture_permitted()`; added `"consent_gate"` to `ALLOWED_EDGE_MEDIA_TYPES` and `internal_ws` handler.
- [session.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/session.py) (`+39/-6` in D.6, `+53/-...` vs `ab90150`): Scoped `_DISCLOSURE_SPEAK_AUTH` to `Optional[Tuple[int, str, int]]` (`(id(self), nonce, id(owner_task))`) + `_active_disclosure_nonce`; required `emitted_audio_bytes > 0 and saw_final_chunk` in `_run_tts()` for `_last_speak_completed = True`; cancelled/awaited `_speak_task` and re-raised external `CancelledError` in `speak()`.
- [livekit_agent.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/core/livekit_agent.py) (`+11/-2`): Gated `speak_text_to_room()` and `_stream_speech_loop()` on `getattr(self.session, "disclosure_satisfied", True)`.
- [server.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/src/web/server.py) (`+10/-3`): Moved `await websocket.accept()` and `app.state.active_streams[stream_key]` registration after `CarrierMediaSessionRunner(...)` construction and before `await runner.start()`, closing WebSocket (`1011`) if `runner.start()` fails.
- [conftest.py](file:///Users/karthikeya.s/Documents/agent/tests/conftest.py) (`+125/-7` in D.6): Wrapped `psycopg.Connection.connect`, `psycopg.AsyncConnection.connect`, `psycopg_pool.ConnectionPool._connect`, `psycopg_pool.AsyncConnectionPool._connect`, and pre-bound `apply_schema_migrations` module references; rejected disallowed libpq override `**kwargs` (`_DISALLOWED_LIBPQ_CONNECT_KWARGS`) with `RuntimeDatabaseIdentityError`; rolled back non-autocommit connections after marker checks.
- [test_phone_disclosure_and_speak_auth.py](file:///Users/karthikeya.s/Documents/agent/poc/voice-agent/tests/test_phone_disclosure_and_speak_auth.py): Added 5 regression tests (`test_carrier_edge_handle_blocks_pre_disclosure_and_unconsented_audio`, `test_empty_and_truncated_tts_cannot_open_disclosure_gate`, `test_livekit_speak_text_to_room_blocked_until_disclosure_satisfied`, `test_child_task_cannot_inherit_disclosure_speak_auth_and_cancel_propagates`, `test_server_carrier_ws_accepts_before_runner_start`).
- [test_root_pg_fixture_isolation.py](file:///Users/karthikeya.s/Documents/agent/tests/test_root_pg_fixture_isolation.py): Added 3 regression tests (`test_connection_and_pool_apis_cannot_bypass_root_guard`, `test_disallowed_libpq_override_kwargs_rejected`, `test_guarded_connect_rolls_back_non_autocommit_after_marker_check`).

---

## 4. Consent-Policy Decisions Made vs. Unresolved (F-02)
- **Existing Repository Behavior Observed:**
  - On `CarrierMediaSessionRunner` (`media_runtime.py`), `_inbound_capture_permitted()` gates **both** persistent capture (`_capture_buffer`) and live STT (`stt.push_audio`) on `disclosure_satisfied and recording_consent_state == "GRANTED" and not recording_suppressed` (fail-closed when `recording_consent_granted=False`).
  - On `VoiceSession.handle_user_audio_chunk()` (`session.py:404-408`), `recording_consent_state == "GRANTED" and not recording_suppressed` gates `_capture_buffer.append(chunk)`, while `stt.push_audio(chunk)` is gated on `disclosure_satisfied` (verified by pre-existing `test_worker_interrupt_handler.py:550-553`, which explicitly asserts `len(_capture_buffer) == 0` and `stt._received_audio_bytes == len(pcm)` after `revoke_recording_consent()`).
- **Decision Made:** Per D.6 instructions (*"implement no speculative consent semantics"*), neither `VoiceSession` nor `test_worker_interrupt_handler.py` was altered to invent a new WebRTC STT consent policy. `CarrierMediaSessionRunner` and `CarrierMediaEdge` remain fail-closed for both capture and STT until disclosure + recording consent are granted.
- **Unresolved Product/Compliance Decision Requiring Maintainer Clarification:** Whether LiveKit WebRTC `VoiceSession` should also block transient `stt.push_audio()` when `recording_consent_state` is `"NONE"`, `"PENDING"`, or `"REVOKED"` (which would require updating `test_worker_interrupt_handler.py:553`), or whether `recording_consent_state` governs persistent recording only on WebRTC sessions.

---

## 5. Tests Added & Purpose
- `test_carrier_edge_handle_blocks_pre_disclosure_and_unconsented_audio` (F-01)
- `test_empty_and_truncated_tts_cannot_open_disclosure_gate` (F-03)
- `test_livekit_speak_text_to_room_blocked_until_disclosure_satisfied` (F-04)
- `test_child_task_cannot_inherit_disclosure_speak_auth_and_cancel_propagates` (F-05)
- `test_server_carrier_ws_accepts_before_runner_start` (F-07)
- `test_connection_and_pool_apis_cannot_bypass_root_guard` (B-01, B-03)
- `test_disallowed_libpq_override_kwargs_rejected` (B-02)
- `test_guarded_connect_rolls_back_non_autocommit_after_marker_check` (B-04)

---

## 6. Exact Commands & Test Results
1. **Focused Phone Disclosure & Interrupt Suite (`poc/voice-agent`):**
   - Command: `.venv/bin/pytest -q tests/test_phone_disclosure_and_speak_auth.py tests/test_worker_interrupt_handler.py`
   - Result: **`32 passed in 4.66s`** (`exit_code=0`, `SELF-VERIFIED (OFFLINE)`).
2. **Focused Root PG Isolation, P04 & CarrierEdge Suite (repo root):**
   - Command: `poc/voice-agent/.venv/bin/pytest -q tests/test_root_pg_fixture_isolation.py tests/test_p04_telephony_webhooks_and_sessions.py tests/test_phase3b29_1_inbound_edge_integration.py tests/test_phase3b29_carrier_edge_hardening.py`
   - Result: **`18 passed, 9 skipped in 1.16s`** (`exit_code=0`, `SELF-VERIFIED (OFFLINE)`). All 9 skips are PostgreSQL scratch-DB skips.
3. **Full Offline Baseline (`poc/voice-agent`):**
   - Command: `.venv/bin/pytest -q -m "not integration" --ignore=tests/test_live_sfu_integration.py -rs`
   - Result: **`343 passed, 34 skipped in 20.30s`** (`exit_code=0`, `Python 3.14.6`, `pytest 9.2.0`, `SELF-VERIFIED (OFFLINE)`).
   - Comparison vs. D.5 (`338 passed, 34 skipped`): `+5` passed from the 5 new tests in `test_phone_disclosure_and_speak_auth.py`; all 34 skips are PostgreSQL scratch-DB skips (`NEXUS_DB_TEST_URL` / `NEXUS_DB_TEST_MAINT_URL` unset).

---

## 7. Isolation & Canary Methodology
- No real PostgreSQL connections were opened; `NEXUS_ALLOW_DESTRUCTIVE_TEST_DB` remained unset for all runs except monkeypatched unit checks with fake/mocked connections.
- Guard coverage was verified via unit tests invoking `psycopg.connect`, `psycopg.Connection.connect`, `psycopg.AsyncConnection.connect`, `psycopg_pool.ConnectionPool._connect`, `psycopg_pool.AsyncConnectionPool._connect`, pre-bound `apply_schema_migrations`, and libpq override kwargs.

---

## 8. Secret-Scanning Results
- `gitleaks detect --no-git --source="$f" --redact --no-banner` on `carrier_edge.py`, `session.py`, `livekit_agent.py`, `server.py`, `tests/conftest.py`, `test_phone_disclosure_and_speak_auth.py`, `test_root_pg_fixture_isolation.py`, and `D6_REMEDIATION_REPORT.md`: **`GITLEAKS_D6_CLEAN`** (zero leaks found).

---

## 9. Findings Not Fixed & Why
- **F-02 [High] (WebRTC `VoiceSession` STT consent):** Intentionally preserved pending maintainer policy clarification (see Section 4).
- **F-06 [Medium] (Live consent collection & caller-decline flow):** Out of local D.6 scope; requires product/compliance decision on DTMF/verbal opt-in UX and carrier call termination flow.
- **C-01 / C-02 / B-05 (D.3 Evidence Docs):** D.3/D.5 evidence files were preserved unchanged per D.6 Section 6.

---

## 10. Remaining Blockers & Final D.6 Decision
- **Independent Security Review:** `BLOCKED: REVIEWER UNASSIGNED` (D.3 + D.6 changes require independent review).
- **Recording-Disclosure & STT Consent Policy Approval:** `BLOCKED` (Product/Compliance sign-off required).
- **Live Checks (`NOT_RUN` / `BLOCKED`):** `NEXUS_ACCEPTANCE_REAL_AUDIO=1`, live Exotel/Twilio PSTN media, Python 3.12 runtime `pytest`, and authorized PostgreSQL 16 scratch/staging acceptance.
- **Final Posture:** **`NOT READY`** — no commits, pushes, or external acceptance were executed.
